"""Retry rate-limited model requests (HTTP 429) during an eval run.

A hosted endpoint with a per-minute request limit answers 429 when a run's
parallel cases outpace it. Without a retry those cases would be scored as
errors, which says nothing about the model. ``RetryingClient`` waits and
sends the same request again, up to ``RetryPolicy.max_attempts`` in all:

- the wait is the server's ``Retry-After`` when it sends one, otherwise an
  exponential backoff with full jitter (a random wait up to
  ``base_delay * 2**retry``); either way at most ``max_delay`` seconds;
- only 429 is retried. Every other status, including the other 4xx, and every
  non-HTTP error is raised at once, as without the wrapper;
- the request is not changed, so a retried case is graded exactly like one
  that was not;
- ``retries`` counts the retries this client made; the runner reports it per
  run, and the benchmark per case and per suite.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from haikeilabs.agentware.evals.models import ModelHTTPError, ModelResult, parse_retry_after

__all__ = ["RetryPolicy", "RetryingClient", "parse_retry_after", "RATE_LIMITED"]

RATE_LIMITED = 429


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 6
    """Requests in all, the first one included."""
    base_delay: float = 2.0
    """Backoff window for the first retry, in seconds; it doubles per retry."""
    max_delay: float = 60.0
    """Longest single wait, in seconds (also caps ``Retry-After``)."""

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must not be negative")

    def delay(
        self, retry: int, retry_after: float | None, jitter: Callable[[float], float]
    ) -> float:
        """Seconds to wait before retry number ``retry`` (0-based)."""
        if retry_after is not None:
            return min(retry_after, self.max_delay)
        return jitter(min(self.base_delay * (2**retry), self.max_delay))


def _full_jitter(upper: float) -> float:
    return random.uniform(0.0, upper)


class RetryingClient:
    """Wraps a model client; retries its ``complete`` on HTTP 429 only."""

    def __init__(
        self,
        inner: Any,
        policy: RetryPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[float], float] = _full_jitter,
    ):
        self.inner = inner
        self.policy = policy or RetryPolicy()
        # Looked up at call time so tests can patch ``time.sleep``.
        self._sleep = sleep
        self._jitter = jitter
        self.retries = 0

    def complete(self, messages: list[dict[str, Any]], *args: Any, **kwargs: Any) -> ModelResult:
        for attempt in range(self.policy.max_attempts):
            try:
                result: ModelResult = self.inner.complete(messages, *args, **kwargs)
                return result
            except ModelHTTPError as exc:
                last = attempt == self.policy.max_attempts - 1
                if exc.status != RATE_LIMITED or last:
                    raise
                wait = self.policy.delay(attempt, exc.retry_after, self._jitter)
                self.retries += 1
                (self._sleep or time.sleep)(wait)
        raise AssertionError("unreachable")  # pragma: no cover
