import asyncio
import logging
import threading
import time

import httpx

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
            tool_calls=[ToolCall("c", "lookup", {"token": "secret-value"})],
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

    async def push_transcript_records(self, run_id, records):
        if self.offline:
            raise OSError("offline")
        self.calls.append((run_id, records))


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
    assert [record["record_seq"] for record in records] == [1, 2, 3, 4, 5]
    assert sum(record["role"] == "human" for record in records) == 2
    assert all(record["harness_kind"] == "sdk" for record in records)
    assert "reasoning" not in str(records)


def test_permanent_c10_rejection_drops_batch():
    class Rejecting(Pusher):
        async def push_transcript_records(self, run_id, records):
            raise KeiProxySocketError("proxy_error", "bad request", status_code=400)

    recorder = TranscriptRecorder(Rejecting(), max_bytes=4096)
    recorder.wrap(TranscriptTrace(SESSION, RUN), Backend()).complete([])
    asyncio.run(recorder.flush_transcript())
    assert recorder.buffered_bytes == 0
    assert recorder.overflow_counts["permanent_rejection"] == 1


def test_transcript_close_deadline_accounts_for_drops():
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
    assert recorder.buffered_bytes == 0
    assert recorder.overflow_count > 0
    assert recorder.overflow_counts["shutdown_deadline"] == 1
