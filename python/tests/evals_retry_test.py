"""Retry on HTTP 429 (rate limited) in the eval runner.

A rate-limited request is retried with backoff and counted; every other
error, including any other 4xx, fails at once as before.
"""

from __future__ import annotations

import email.message
import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from haikeilabs.agentware.evals.benchmark import SuiteResult, build_benchmark
from haikeilabs.agentware.evals.models import ModelHTTPError, ModelResult, OpenAIClient
from haikeilabs.agentware.evals.retry import RetryingClient, RetryPolicy, parse_retry_after
from haikeilabs.agentware.evals.runner import EvalResult, EvalRunner
from haikeilabs.agentware.evals.suite import load_suite
from haikeilabs.agentware.evals.table import combine_repeats, run_suite

OK = ModelResult(content="done", tool_calls=[], finish_reason="stop", usage={})


def _limited(retry_after: float | None = None) -> ModelHTTPError:
    return ModelHTTPError(429, "rate limited", retry_after=retry_after)


class _Flaky:
    """Raises the queued errors, then replies "done"."""

    def __init__(self, errors: list[Exception]):
        self.errors = list(errors)
        self.calls = 0

    def complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> ModelResult:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return OK


def _retrying(inner: Any, **policy: Any) -> tuple[RetryingClient, list[float]]:
    slept: list[float] = []
    client = RetryingClient(
        inner, RetryPolicy(**policy), sleep=slept.append, jitter=lambda upper: upper
    )
    return client, slept


class TestRetryingClient:
    def test_retries_429_then_succeeds_and_counts(self) -> None:
        inner = _Flaky([_limited(), _limited()])
        client, slept = _retrying(inner, max_attempts=5, base_delay=1.0, max_delay=60.0)
        assert client.complete([]) is OK
        assert inner.calls == 3
        assert client.retries == 2
        assert len(slept) == 2

    def test_exponential_backoff_bounded_by_max_delay(self) -> None:
        inner = _Flaky([_limited()] * 4)
        client, slept = _retrying(inner, max_attempts=5, base_delay=1.0, max_delay=5.0)
        client.complete([])
        # jitter returns its upper bound here: 1, 2, 4, then capped at 5.
        assert slept == [1.0, 2.0, 4.0, 5.0]

    def test_jitter_picks_within_the_backoff_window(self) -> None:
        seen: list[float] = []

        def jitter(upper: float) -> float:
            seen.append(upper)
            return upper / 2

        slept: list[float] = []
        client = RetryingClient(
            _Flaky([_limited(), _limited()]),
            RetryPolicy(max_attempts=3, base_delay=2.0, max_delay=60.0),
            sleep=slept.append,
            jitter=jitter,
        )
        client.complete([])
        assert seen == [2.0, 4.0]
        assert slept == [1.0, 2.0]

    def test_honors_retry_after(self) -> None:
        inner = _Flaky([_limited(retry_after=7.0)])
        client, slept = _retrying(inner, max_attempts=3, base_delay=1.0, max_delay=60.0)
        client.complete([])
        assert slept == [7.0]

    def test_retry_after_is_capped_at_max_delay(self) -> None:
        inner = _Flaky([_limited(retry_after=600.0)])
        client, slept = _retrying(inner, max_attempts=3, base_delay=1.0, max_delay=30.0)
        client.complete([])
        assert slept == [30.0]

    def test_gives_up_after_max_attempts(self) -> None:
        inner = _Flaky([_limited()] * 10)
        client, slept = _retrying(inner, max_attempts=3, base_delay=1.0, max_delay=60.0)
        with pytest.raises(ModelHTTPError) as exc:
            client.complete([])
        assert exc.value.status == 429
        assert inner.calls == 3
        assert client.retries == 2
        assert len(slept) == 2

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 413, 422])
    def test_never_retries_other_4xx(self, status: int) -> None:
        inner = _Flaky([ModelHTTPError(status, "nope")])
        client, slept = _retrying(inner, max_attempts=5)
        with pytest.raises(ModelHTTPError):
            client.complete([])
        assert inner.calls == 1
        assert slept == [] and client.retries == 0

    def test_never_retries_non_http_errors(self) -> None:
        inner = _Flaky([TimeoutError("slow")])
        client, slept = _retrying(inner, max_attempts=5)
        with pytest.raises(TimeoutError):
            client.complete([])
        assert inner.calls == 1 and slept == []

    def test_passes_arguments_through_unchanged(self) -> None:
        seen: dict[str, Any] = {}

        class _Echo:
            def complete(self, messages: list[dict[str, Any]], **kwargs: Any) -> ModelResult:
                seen.update(kwargs, messages=messages)
                return OK

        client, _ = _retrying(_Echo())
        client.complete([{"role": "user", "content": "u"}], tools=None, max_tokens=7)
        assert seen == {
            "messages": [{"role": "user", "content": "u"}],
            "tools": None,
            "max_tokens": 7,
        }

    def test_policy_rejects_fewer_than_one_attempt(self) -> None:
        with pytest.raises(ValueError):
            RetryPolicy(max_attempts=0)


class TestParseRetryAfter:
    def test_seconds(self) -> None:
        assert parse_retry_after("12") == 12.0
        assert parse_retry_after(" 1.5 ") == 1.5

    def test_http_date_in_the_past_is_zero(self) -> None:
        assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0

    @pytest.mark.parametrize("value", [None, "", "soon", "-3"])
    def test_unusable_values(self, value: str | None) -> None:
        assert parse_retry_after(value) is None


class TestClientRaisesTypedError:
    def _http_error(self, code: int, headers: dict[str, str]) -> urllib.error.HTTPError:
        msg = email.message.Message()
        for key, value in headers.items():
            msg[key] = value
        return urllib.error.HTTPError(
            "https://example.invalid/v1/chat/completions",
            code,
            "err",
            msg,
            io.BytesIO(b'{"error": "rate limited"}'),
        )

    def test_openai_client_carries_status_and_retry_after(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail(*_a: Any, **_k: Any) -> None:
            raise self._http_error(429, {"Retry-After": "3"})

        monkeypatch.setattr("urllib.request.urlopen", fail)
        client = OpenAIClient("m", base_url="https://example.invalid/v1", api_key="k")
        with pytest.raises(ModelHTTPError) as exc:
            client.complete([{"role": "user", "content": "u"}])
        assert exc.value.status == 429
        assert exc.value.retry_after == 3.0
        # Same message as before, and still a RuntimeError for existing callers.
        assert str(exc.value).startswith("HTTP 429: ")
        assert isinstance(exc.value, RuntimeError)


# --- runner and benchmark ------------------------------------------------------


def _suite_file(tmp_path: Path) -> Path:
    path = tmp_path / "s.json"
    path.write_text(
        json.dumps(
            {
                "schema": "agentware.eval-suite.v1",
                "suite": "evals.retry",
                "kind": "agent",
                "system_prompt": "sys",
                "tools": [
                    {
                        "type": "function",
                        "function": {"name": "noop", "parameters": {"type": "object"}},
                    }
                ],
                "repeats": 2,
                "cases": [{"id": "x", "prompt": "p", "expect": {"tool": None}}],
            }
        )
    )
    return path


class TestRunnerCountsRetries:
    def test_table_case_reports_its_retries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        flaky = _Flaky([_limited(), _limited()])
        monkeypatch.setattr(
            "haikeilabs.agentware.evals.runner.create_model_client", lambda *a, **k: flaky
        )
        monkeypatch.setattr("haikeilabs.agentware.evals.retry.time.sleep", lambda _s: None)
        suite = load_suite(_suite_file(tmp_path))
        result = EvalRunner(base_url="stub").run_table_case(suite.cases[0], "m", lambda n, a: "{}")
        assert result.success, result.error
        assert result.retries == 2

    def test_retries_sum_into_case_and_suite_benchmark(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Each repeat gets its own client: one 429 on the first, none on the second.
        clients = iter([_Flaky([_limited()]), _Flaky([])])
        monkeypatch.setattr(
            "haikeilabs.agentware.evals.runner.create_model_client",
            lambda *a, **k: next(clients),
        )
        monkeypatch.setattr("haikeilabs.agentware.evals.retry.time.sleep", lambda _s: None)
        suite = load_suite(_suite_file(tmp_path))
        result = run_suite(
            EvalRunner(base_url="stub"), suite, "m", lambda n, a: "{}", log=lambda _: None
        )
        assert result.cases[0].retries == 1
        assert result.retries == 1
        doc = build_benchmark([result], "p", "m", sha="x", created_at="t")
        assert doc["results"][0]["retries"] == 1
        assert doc["results"][0]["cases"][0]["retries"] == 1

    def test_combine_repeats_sums_retries(self) -> None:
        runs = [
            EvalResult("c", "m", True, 1, [], retries=2),
            EvalResult("c", "m", True, 1, [], retries=3),
        ]
        assert combine_repeats("c", runs).retries == 5

    def test_suite_without_retries_reports_zero(self) -> None:
        suite = SuiteResult(
            "s", "agent", [combine_repeats("c", [EvalResult("c", "m", True, 1, [])])]
        )
        assert suite.retries == 0
        doc = build_benchmark([suite], "p", "m", sha="x", created_at="t")
        assert doc["results"][0]["retries"] == 0
        assert doc["results"][0]["cases"][0]["retries"] == 0
