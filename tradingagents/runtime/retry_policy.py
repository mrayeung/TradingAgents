"""Shared retry policy for LLM and data calls.

Retry only transient failures: HTTP 429, 500–504, timeouts, and connection
errors. Back off 1s, 2s, 4s, 8s plus jitter, at most 4 attempts, and honor
``Retry-After`` when the server sends one. Five consecutive transient
failures open a circuit breaker; later calls are skipped. HTTP 400, 401,
402 (EODHD quota), 403, and 404 fail on the first attempt.

Logic-loop stops and budget overruns are not transient and are not retried.
Client SDKs are constructed with ``llm_max_retries=0`` so this layer is the
only retry.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import TypeVar

from tradingagents.runtime.guardrails import BudgetExceeded, account_usage, current_budget

T = TypeVar("T")

TRANSIENT_STATUSES = frozenset({429, 500, 501, 502, 503, 504})
PERMANENT_STATUSES = frozenset({400, 401, 402, 403, 404})
BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0)
MAX_ATTEMPTS = 4
CIRCUIT_FAILURE_THRESHOLD = 5
JITTER_SECONDS = 0.25

_TRANSIENT_TYPES = frozenset({
    "Timeout",
    "TimeoutError",
    "ConnectTimeout",
    "ReadTimeout",
    "APITimeoutError",
    "APIConnectionError",
    "ConnectionError",
    "ConnectError",
})


class CircuitOpenError(RuntimeError):
    """The breaker is open. Callers should fall back or skip."""


class LogicLoopError(RuntimeError):
    """A repeated tool call. Not an HTTP failure and not retried."""


class RetryPolicy:
    """One breaker and one attempt counter. Tests use a private instance."""

    def __init__(
        self,
        *,
        sleeper: Callable[[float], None] | None = None,
        rng: Callable[[], float] | None = None,
        clock: Callable[[], float] | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        failure_threshold: int = CIRCUIT_FAILURE_THRESHOLD,
    ):
        self.sleeper = sleeper or time.sleep
        self.rng = rng or random.random
        self.clock = clock or time.monotonic
        self.max_attempts = max_attempts
        self.failure_threshold = failure_threshold
        self.consecutive = 0
        self.open = False

    def call(self, fn: Callable[[], T], *, budget=None) -> T:
        if self.open:
            raise CircuitOpenError("circuit breaker open; skipping call")
        meter = budget if budget is not None else current_budget()
        for attempt in range(1, self.max_attempts + 1):
            if meter is not None:
                meter.charge(0.0, attempts=1)
            started = self.clock()
            try:
                result = fn()
            except BudgetExceeded:
                raise
            except Exception as exc:
                if meter is not None:
                    meter.charge(max(0.0, self.clock() - started), attempts=0)
                if not is_transient(exc):
                    raise
                self.consecutive += 1
                if self.consecutive >= self.failure_threshold:
                    self.open = True
                    raise CircuitOpenError(
                        "circuit breaker open after "
                        f"{self.consecutive} consecutive failures; skipping call"
                    ) from exc
                if attempt >= self.max_attempts:
                    raise
                delay = retry_after_seconds(exc)
                if delay is None:
                    base = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
                    delay = base + (self.rng() * JITTER_SECONDS)
                self.sleeper(delay)
                if meter is not None:
                    meter.charge(delay, attempts=0)
                continue
            else:
                if meter is not None:
                    meter.charge(max(0.0, self.clock() - started), attempts=0)
                    observed = account_usage(result)
                    if observed.is_usage:
                        meter.settle_usage(observed, result)
                self.consecutive = 0
                return result
        raise RuntimeError("retry loop exited without a result")


shared_policy = RetryPolicy()


def call_with_retry(fn: Callable[[], T], *, policy: RetryPolicy | None = None, budget=None) -> T:
    """Run ``fn`` through the shared policy, or through ``policy`` in tests."""
    return (policy if policy is not None else shared_policy).call(fn, budget=budget)


def status_code_of(exc: BaseException) -> int | None:
    for attr in ("status_code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if isinstance(code, int):
        return code
    return None


def is_transient(exc: BaseException) -> bool:
    """True only for the failures this layer is allowed to retry."""
    if isinstance(exc, (LogicLoopError, BudgetExceeded, CircuitOpenError)):
        return False
    status = status_code_of(exc)
    if status in PERMANENT_STATUSES:
        return False
    if status in TRANSIENT_STATUSES:
        return True
    names = {cls.__name__ for cls in type(exc).mro()}
    return bool(names & _TRANSIENT_TYPES)


def retry_after_seconds(exc: BaseException) -> float | None:
    """``Retry-After`` in seconds, including zero. None when the header is absent."""
    raw = getattr(exc, "retry_after", None)
    if raw is None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            raw = headers.get("Retry-After")
    if raw is None or raw == "":
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


def raise_if_retryable(response) -> None:
    """Raise a transient HTTP error so :func:`call_with_retry` can back off."""
    status = getattr(response, "status_code", None)
    if status not in TRANSIENT_STATUSES:
        return
    import requests

    err = requests.HTTPError(f"HTTP {status}")
    err.response = response
    raise err
