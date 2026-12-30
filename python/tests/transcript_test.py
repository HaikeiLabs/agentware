import asyncio
import json
import logging
import threading
import time
from pathlib import Path

import httpx

import haikeilabs.agentware.middleware.transcript as transcript_module
from haikeilabs.agentware.kei.runtime_socket import (
    KeiProxySocketAuthorizeClient,
    KeiProxySocketError,
)
from haikeilabs.agentware.llm.request import Message, Role
from haikeilabs.agentware.llm.response import Response, ToolCall
from haikeilabs.agentware.middleware.transcript import TranscriptRecorder, TranscriptTrace

SESSION = "0193f6a2-7c1e-7b3a-9d2e-4f8a1c2b3d4e"
RUN = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f70"


class Backend:
    def complete(self, messages, tools=None):
        return Response(
            content="done",
            reasoning="hidden",
            tool_calls=[ToolCall("call-1", "lookup", {"token": "secret-value"})],
        )

    def supports_native_tool_calling(self):
        return True

    def model_name(self):
        return "test"

    def context_window_size(self):
        return 4096


class Pusher:
    def __init__(self):
        self.offline = True
        self.calls = []
        self.close_calls = []

    async def push_transcript_records(self, run_id, records):
        if self.offline:
            raise OSError("offline")
        self.calls.append((run_id, records))

    async def close_transcript_session(self, run_id):
        if self.offline:
            raise OSError("offline")
        self.close_calls.append(run_id)


def test_transcript_rejects_unverified_trace_identity():
    recorder = TranscriptRecorder(Pusher(), max_bytes=4096)
    try:
        recorder.wrap(TranscriptTrace("not-a-trace", RUN), Backend())
    except ValueError:
        pass
    else:
        raise AssertionError("unverified trace identity was accepted")


def test_transcript_redacts_and_recovery_flush(caplog):
    pusher = Pusher()
    recorder = TranscriptRecorder(pusher, max_bytes=4096)
    backend = recorder.wrap(TranscriptTrace(SESSION, RUN), Backend())
    backend.complete([Message(Role.USER, "Bearer abcdefghijklmnop")])
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            try:
                asyncio.run(recorder.flush_transcript())
            except OSError:
                pass
    assert sum("transcript capture off" in record.message for record in caplog.records) == 1
    pusher.offline = False
    asyncio.run(recorder.flush_transcript())
    assert recorder.buffered_bytes == 0
    assert pusher.calls[0][0] == RUN
    assert "[REDACTED]" in str(pusher.calls[0][1])


def test_transcript_100_sessions_share_bounded_serialized_buffer():
    recorder = TranscriptRecorder(Pusher(), max_bytes=64 * 1024)
    failures = []

    def record(i):
        try:
            run = f"0193f6a2-7c1f-7d10-8a11-2b3c4d5e{i:04x}"
            backend = recorder.wrap(TranscriptTrace(SESSION, run), Backend())
            for _ in range(10):
                backend.complete([Message(Role.USER, "x" * 300)])
        except Exception as exc:  # pragma: no cover - assertion reports worker failure
            failures.append(exc)

    threads = [threading.Thread(target=record, args=(i,)) for i in range(100)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failures
    assert recorder.buffered_bytes <= 64 * 1024
    assert all(
        isinstance(entry[1], bytes) and len(entry[1]) == entry[2] for entry in recorder._queue
    )
    assert sum(entry[2] for entry in recorder._queue) == recorder.buffered_bytes
    assert recorder.overflow_count > 0
    assert recorder.overflow_counts["buffer_overflow"] > 0


def test_socket_pusher_posts_authenticated_c10_contract():
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(202)

    client = KeiProxySocketAuthorizeClient(
        socket_path="/tmp/runtime.sock",
        env={"KEI_RUNTIME_TOKEN": "runtime-secret"},
        transport=httpx.MockTransport(respond),
    )
    asyncio.run(client.push_transcript_records(RUN, [{"trace": {"agent_run_id": RUN}}]))
    assert seen[0].url.path == "/v1/transcript-records"
    assert seen[0].headers["authorization"] == "Bearer runtime-secret"
    assert seen[0].read().decode().find('"agent_run_id"') >= 0
    asyncio.run(client.close_transcript_session(RUN))
    close_body = json.loads(seen[1].read())
    assert seen[1].url.path == "/v1/transcript-records"
    assert seen[1].headers["authorization"] == "Bearer runtime-secret"
    assert close_body == {"agent_run_id": RUN, "records": [], "session_closed": True}


def test_cumulative_histories_record_only_new_messages():
    pusher = Pusher()
    pusher.offline = False
    recorder = TranscriptRecorder(pusher, max_bytes=4096)
    backend = recorder.wrap(TranscriptTrace(SESSION, RUN), Backend())
    backend.complete([Message(Role.USER, "first")])
    backend.complete(
        [
            Message(Role.USER, "first"),
            Message(Role.ASSISTANT, "done"),
            Message(Role.USER, "second"),
        ]
    )
    asyncio.run(recorder.flush_transcript())
    records = pusher.calls[0][1]
    assert [record["record_seq"] for record in records] == [1, 2, 3, 4, 5, 6, 7]
    assert sum(record["role"] == "human" for record in records) == 2
    assert all(record["harness_kind"] == "sdk" for record in records)
    assert any(record["role"] == "reasoning" for record in records)
    assert "hidden" in str(records)
    tool_record = records[-1]
    golden_path = (
        Path(__file__).resolve().parents[2] / "fixtures/kei/transcript-sdk-tool-call-v1.json"
    )
    golden = json.loads(golden_path.read_text())
    assert {key: tool_record.get(key) for key in golden} == golden


def test_periodic_flush_runs_without_explicit_flush(monkeypatch):
    monkeypatch.setattr(transcript_module, "TRANSCRIPT_FLUSH_INTERVAL_SECONDS", 0.01)
    pusher = Pusher()
    pusher.offline = False
    recorder = TranscriptRecorder(pusher, max_bytes=4096)
    recorder.wrap(TranscriptTrace(SESSION, RUN), Backend()).complete([])
    deadline = time.monotonic() + 1.0
    while not pusher.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pusher.calls
    asyncio.run(recorder.close(timeout=0.2))


def test_same_length_compaction_is_recorded_as_new_snapshot():
    pusher = Pusher()
    pusher.offline = False
    recorder = TranscriptRecorder(pusher, max_bytes=8192)
    backend = recorder.wrap(TranscriptTrace(SESSION, RUN), Backend())
    backend.complete([Message(Role.USER, "before"), Message(Role.ASSISTANT, "stable")])
    backend.complete([Message(Role.USER, "compacted summary"), Message(Role.ASSISTANT, "stable")])
    asyncio.run(recorder.flush_transcript())
    records = pusher.calls[0][1]
    assert len(records) == 8
    assert "compacted summary" in str(records[4])


def test_c10_status_classification_drops_only_typed_permanent_errors():
    for status, code in (
        (400, "invalid_transcript_request"),
        (413, "transcript_request_too_large"),
        (409, "transcript_capture_disabled"),
        (409, "transcript_capture_epoch_stale"),
        (409, "transcript_session_closed"),
    ):

        class Rejecting(Pusher):
            async def push_transcript_records(self, run_id, records):
                raise KeiProxySocketError(
                    "proxy_error", "C10 response", code=code, status_code=status
                )

        recorder = TranscriptRecorder(Rejecting(), max_bytes=4096)
        recorder.wrap(TranscriptTrace(SESSION, RUN), Backend()).complete([])
        asyncio.run(recorder.flush_transcript())
        assert recorder.buffered_bytes == 0
        assert recorder.overflow_counts["permanent_rejection"] > 0

    for status, code in (
        (401, "invalid_runtime_token"),
        (503, "capture_unavailable"),
        (409, "other_conflict"),
    ):

        class Transient(Pusher):
            async def push_transcript_records(self, run_id, records):
                raise KeiProxySocketError(
                    "proxy_error", "C10 response", code=code, status_code=status
                )

        recorder = TranscriptRecorder(Transient(), max_bytes=4096)
        recorder.wrap(TranscriptTrace(SESSION, RUN), Backend()).complete([])
        try:
            asyncio.run(recorder.flush_transcript())
        except KeiProxySocketError:
            pass
        else:
            raise AssertionError(f"status {status}/{code} was not reported")
        assert recorder.buffered_bytes > 0
        try:
            asyncio.run(recorder.close(timeout=0.05))
        except KeiProxySocketError:
            pass


def test_valid_records_after_typed_conflict_still_flush():
    bad_run = RUN
    good_run = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f71"

    class MixedPusher(Pusher):
        async def push_transcript_records(self, run_id, records):
            self.calls.append((run_id, records))
            if run_id == bad_run:
                raise KeiProxySocketError(
                    "proxy_error",
                    "C10 response",
                    code="transcript_session_closed",
                    status_code=409,
                )

    pusher = MixedPusher()
    recorder = TranscriptRecorder(pusher, max_bytes=4096)
    recorder._record(TranscriptTrace(SESSION, bad_run), 1, "agent", "message", {"text": "closed"})
    recorder._record(TranscriptTrace(SESSION, good_run), 1, "agent", "message", {"text": "valid"})
    asyncio.run(recorder.flush_transcript())
    assert [run_id for run_id, _ in pusher.calls] == [bad_run, good_run]
    assert recorder.overflow_counts["permanent_rejection"] == 1
    assert recorder.buffered_bytes == 0


def test_transcript_close_deadline_preserves_transient_records():
    class Stalled(Pusher):
        async def push_transcript_records(self, run_id, records):
            await asyncio.Event().wait()

    recorder = TranscriptRecorder(Stalled(), max_bytes=4096)
    recorder.wrap(TranscriptTrace(SESSION, RUN), Backend()).complete([])
    started = time.monotonic()
    try:
        asyncio.run(recorder.close(timeout=0.01))
    except asyncio.TimeoutError:
        pass
    else:
        raise AssertionError("close unexpectedly succeeded against a stalled socket")
    assert time.monotonic() - started < 1.0
    assert recorder.buffered_bytes > 0
    assert recorder.overflow_counts.get("shutdown_deadline", 0) == 0


def test_close_after_empty_buffer_sends_final_request_per_recorded_run():
    pusher = Pusher()
    pusher.offline = False
    second_run = "0193f6a2-7c1f-7d10-8a11-2b3c4d5e6f71"
    recorder = TranscriptRecorder(pusher, max_bytes=4096)
    recorder._record(TranscriptTrace(SESSION, RUN), 1, "agent", "message", {"text": "one"})
    recorder._record(TranscriptTrace(SESSION, second_run), 1, "agent", "message", {"text": "two"})
    awaitable = recorder.flush_transcript()
    asyncio.run(awaitable)
    assert recorder.buffered_bytes == 0
    assert pusher.close_calls == []
    asyncio.run(recorder.close(timeout=0.2))
    assert pusher.close_calls == [RUN, second_run]
    assert len(pusher.calls) == 2


def test_close_flushes_nonempty_buffer_before_close_signal():
    pusher = Pusher()
    pusher.offline = False
    recorder = TranscriptRecorder(pusher, max_bytes=4096)
    recorder._record(TranscriptTrace(SESSION, RUN), 1, "agent", "message", {"text": "pending"})
    asyncio.run(recorder.close(timeout=0.2))
    assert [run_id for run_id, _ in pusher.calls] == [RUN]
    assert pusher.close_calls == [RUN]


def test_close_retries_transient_close_signal_failure_with_empty_buffer():
    class CloseOnce(Pusher):
        def __init__(self):
            super().__init__()
            self.offline = False
            self.close_attempts = 0

        async def close_transcript_session(self, run_id):
            self.close_attempts += 1
            if self.close_attempts == 1:
                raise KeiProxySocketError(
                    "proxy_error",
                    "C10 unavailable",
                    code="transcript_capture_unavailable",
                    status_code=503,
                )
            self.close_calls.append(run_id)

    pusher = CloseOnce()
    recorder = TranscriptRecorder(pusher, max_bytes=4096)
    recorder._record(TranscriptTrace(SESSION, RUN), 1, "agent", "message", {"text": "done"})
    asyncio.run(recorder.flush_transcript())
    assert recorder.buffered_bytes == 0
    try:
        asyncio.run(recorder.close(timeout=0.2))
    except KeiProxySocketError:
        pass
    else:
        raise AssertionError("transient close failure was swallowed")
    asyncio.run(recorder.close(timeout=0.2))
    assert pusher.close_attempts == 2
    assert pusher.close_calls == [RUN]
