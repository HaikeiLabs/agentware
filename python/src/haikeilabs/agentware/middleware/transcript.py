"""Bounded Agentware transcript capture for the authenticated kei-proxy socket."""

from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from haikeilabs.agentware.llm.backend import Backend
    from haikeilabs.agentware.llm.request import Message, ToolDefinition
    from haikeilabs.agentware.llm.response import Response

DEFAULT_TRANSCRIPT_BUFFER_BYTES = 8 * 1024 * 1024
MAX_TRANSCRIPT_REQUEST_BYTES = 1024 * 1024
TRANSCRIPT_FLUSH_INTERVAL_SECONDS = 30


def _permanent_transcript_error(error: BaseException) -> bool:
    status = getattr(error, "status_code", 0)
    code = getattr(error, "code", "")
    return status in (400, 413) or (
        status == 409
        and code
        in {
            "transcript_capture_disabled",
            "transcript_capture_epoch_stale",
            "transcript_session_closed",
        }
    )


class TranscriptPusher(Protocol):
    async def push_transcript_records(
        self, agent_run_id: str, records: list[dict[str, Any]]
    ) -> None: ...

    async def close_transcript_session(self, agent_run_id: str) -> None: ...


@dataclass(frozen=True)
class TranscriptTrace:
    trace_session_id: str
    agent_run_id: str
    parent_agent_run_id: str = ""
    linkage: str = "none"

    def validate(self) -> None:
        for value in (self.trace_session_id, self.agent_run_id):
            parsed = uuid.UUID(value)
            if str(parsed) != value or parsed.version != 7:
                raise ValueError("transcript recorder requires canonical ADR-054 UUIDv7 trace IDs")
        if self.parent_agent_run_id:
            parsed_parent = uuid.UUID(self.parent_agent_run_id)
            if str(parsed_parent) != self.parent_agent_run_id or parsed_parent.version != 7:
                raise ValueError("transcript recorder requires a canonical parent agent run ID")
        if self.linkage not in {"none", "sdk"}:
            raise ValueError("unsupported SDK transcript linkage")
        if bool(self.parent_agent_run_id) != (self.linkage == "sdk"):
            raise ValueError("SDK linkage must match parent_agent_run_id")


_SECRET_PATTERNS = (
    re.compile(r"\bAKIA[0-9A-Z]{16}\b", re.I),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.I),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*[^\s,;]+"),
)
_SECRET_KEYS = ("token", "secret", "password", "api_key", "apikey", "authorization", "credential")


def _role_kind(role: str, has_tool_calls: bool = False) -> tuple[str, str]:
    if role == "system":
        return "system", "message"
    if role == "user":
        return "human", "message"
    if role == "tool":
        return "tool", "tool_result"
    if role == "assistant":
        return "agent", "tool_call" if has_tool_calls else "message"
    return "other", "event"


def _safe(value: Any) -> Any:
    if hasattr(value, "__dataclass_fields__"):
        value = asdict(value)
    if isinstance(value, str):
        for pattern in _SECRET_PATTERNS:
            value = pattern.sub("[REDACTED]", value)
        return value
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            k = str(key)
            if "metadata" in k.lower() or k.lower() in {
                "reasoning",
                "reasoning_content",
                "thinking",
                "thinking_content",
                "extended_thinking",
            }:
                continue
            out[k] = (
                "[REDACTED]" if any(part in k.lower() for part in _SECRET_KEYS) else _safe(item)
            )
        return out
    if isinstance(value, (list, tuple)):
        return [_safe(item) for item in value]
    return value


class TranscriptRecorder:
    """Process-wide byte-bounded buffer, shared by session-specific wrappers."""

    def __init__(
        self,
        pusher: TranscriptPusher,
        *,
        max_bytes: int = DEFAULT_TRANSCRIPT_BUFFER_BYTES,
        logger: logging.Logger | None = None,
    ) -> None:
        if pusher is None:
            raise ValueError("transcript recorder requires an authenticated runtime socket pusher")
        if max_bytes < 0:
            raise ValueError("max_bytes must not be negative")
        configured = os.getenv("KEI_TRANSCRIPT_BUFFER_BYTES")
        if configured is not None:
            try:
                value = int(configured)
                if value >= 0:
                    max_bytes = value
            except ValueError:
                pass
        self._pusher = pusher
        self._max_bytes = max_bytes
        self._logger = logger or logging.getLogger(__name__)
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._queue: list[tuple[str, bytes, int]] = []
        self._runs: list[str] = []
        self._run_set: set[str] = set()
        self._closed_runs: set[str] = set()
        self._closing = False
        self._used = 0
        self._inflight = 0
        self._stop_periodic = threading.Event()
        self._periodic_thread: threading.Thread | None = None
        self._overflow = 0
        self._overflow_counts: dict[str, int] = {}
        self._warned = False
        self._closed = False
        if self._max_bytes > 0:
            self._periodic_thread = threading.Thread(
                target=self._periodic_flush_worker,
                name="agentware-transcript-flush",
                daemon=True,
            )
            self._periodic_thread.start()
            atexit.register(self._atexit_close)

    def _periodic_flush_worker(self) -> None:
        while not self._stop_periodic.wait(TRANSCRIPT_FLUSH_INTERVAL_SECONDS):
            try:
                asyncio.run(self.flush_transcript(timeout=5.0))
            except BaseException as exc:
                self._logger.debug("periodic transcript flush failed: %s", type(exc).__name__)

    def _atexit_close(self) -> None:
        self._stop_periodic.set()

        def flush_at_exit() -> None:
            try:
                asyncio.run(self.close(timeout=5.0))
            except BaseException:
                pass

        worker = threading.Thread(
            target=flush_at_exit, name="agentware-transcript-atexit", daemon=True
        )
        worker.start()
        worker.join(5.5)

    def wrap(self, trace: TranscriptTrace, backend: Backend) -> RecordingBackend:
        trace.validate()
        if backend is None:
            raise ValueError("transcript recorder requires an inference backend")
        return RecordingBackend(self, trace, backend)

    def _drop(self, reason: str, count: int = 1) -> None:
        self._overflow += count
        self._overflow_counts[reason] = self._overflow_counts.get(reason, 0) + count

    def _record(
        self,
        trace: TranscriptTrace,
        seq: int,
        role: str,
        kind: str,
        native: dict[str, Any],
        tool_name: str = "",
        tool_use_id: str = "",
    ) -> None:
        if self._max_bytes == 0:
            return
        with self._lock:
            if self._closed or self._closing:
                return
            trace_ref = {
                "trace_session_id": trace.trace_session_id,
                "agent_run_id": trace.agent_run_id,
                "linkage": trace.linkage,
            }
            if trace.parent_agent_run_id:
                trace_ref["parent_agent_run_id"] = trace.parent_agent_run_id
            try:
                record = {
                    "v": 1,
                    "trace": trace_ref,
                    "source_id": f"sdk:{trace.agent_run_id}",
                    "record_seq": seq,
                    "observed_at": None,
                    "harness_kind": "sdk",
                    "role": role,
                    "kind": kind,
                    **({"tool_name": tool_name} if tool_name else {}),
                    **({"tool_use_id": tool_use_id} if tool_use_id else {}),
                    "native": _safe(native),
                }
                encoded = json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode(
                    "utf-8"
                )
            except Exception:
                self._drop("encoding_error")
                return
            size = len(encoded)
            if size > self._max_bytes:
                self._drop("record_too_large")
                return
            while self._used + size > self._max_bytes and self._queue:
                _, _, dropped = self._queue.pop(0)
                self._used -= dropped
                self._drop("buffer_overflow")
            if self._used + size > self._max_bytes:
                self._drop("buffer_overflow")
                return
            self._queue.append((trace.agent_run_id, encoded, size))
            self._used += size
            if trace.agent_run_id not in self._run_set:
                self._run_set.add(trace.agent_run_id)
                self._runs.append(trace.agent_run_id)

    @property
    def overflow_count(self) -> int:
        with self._lock:
            return self._overflow

    @property
    def overflow_counts(self) -> dict[str, int]:
        with self._lock:
            return dict(self._overflow_counts)

    @property
    def buffered_bytes(self) -> int:
        with self._lock:
            return self._used

    async def flush_transcript(self, timeout: float | None = None) -> None:
        async def locked_flush() -> None:
            while not self._flush_lock.acquire(blocking=False):
                await asyncio.sleep(0.005)
            try:
                await self._flush_transcript_once()
            finally:
                self._flush_lock.release()

        task = asyncio.create_task(locked_flush())
        if timeout is None:
            await task
            return
        done, _ = await asyncio.wait({task}, timeout=max(0, timeout))
        if task in done:
            await task
            return
        task.cancel()
        task.add_done_callback(
            lambda finished: finished.exception() if not finished.cancelled() else None
        )
        raise asyncio.TimeoutError

    async def _flush_transcript_once(self) -> None:
        async def flush() -> None:
            while True:
                with self._lock:
                    if not self._queue:
                        return
                    run_id = self._queue[0][0]
                    batch: list[dict[str, Any]] = []
                    total = 0
                    request_bytes = (
                        len(
                            json.dumps(
                                {"agent_run_id": run_id, "records": []},
                                separators=(",", ":"),
                            ).encode("utf-8")
                        )
                        - 2
                    )
                    batch_entries = []
                    for queued_run, encoded_record, size in self._queue:
                        record = json.loads(encoded_record)
                        if (
                            queued_run != run_id
                            or request_bytes + (1 if batch else 0) + size
                            > MAX_TRANSCRIPT_REQUEST_BYTES
                        ):
                            break
                        batch.append(record)
                        batch_entries.append((queued_run, encoded_record, size))
                        total += size
                        request_bytes += (1 if batch else 0) + size
                    if not batch:
                        _, _, size = self._queue.pop(0)
                        self._used -= size
                        self._drop("request_too_large")
                        continue
                    del self._queue[: len(batch_entries)]
                    self._inflight += len(batch_entries)
                try:
                    await self._pusher.push_transcript_records(run_id, batch)
                except BaseException as exc:
                    status = getattr(exc, "status_code", 0)
                    code = getattr(exc, "code", "")
                    permanent = status in (400, 413) or (
                        status == 409
                        and code
                        in {
                            "transcript_capture_disabled",
                            "transcript_capture_epoch_stale",
                            "transcript_session_closed",
                        }
                    )
                    with self._lock:
                        if self._closed:
                            return
                        if permanent:
                            self._inflight -= len(batch_entries)
                            self._used -= total
                            self._drop("permanent_rejection", len(batch_entries))
                            continue
                        self._inflight -= len(batch_entries)
                        self._queue[0:0] = batch_entries
                        should_warn = not self._warned
                        self._warned = True
                    if should_warn:
                        self._logger.warning(
                            "transcript capture off: no Kei runtime reachable; call flush_transcript() to send later"
                        )
                    raise
                with self._lock:
                    if self._closed:
                        return
                    self._inflight -= len(batch_entries)
                    self._used -= total
                    self._warned = False

        await flush()

    async def close(self, timeout: float = 5.0) -> None:
        """Flush records, then close every run captured by this recorder.

        Transient failures keep buffered records and the pending close signal so
        callers can retry close with a fresh deadline.
        """
        deadline = time.monotonic() + max(timeout, 0)
        with self._lock:
            if self._closed:
                return
            self._closing = True
            runs = tuple(self._runs)
        self._stop_periodic.set()
        try:
            await self.flush_transcript(max(0, deadline - time.monotonic()))
            for run_id in runs:
                with self._lock:
                    if run_id in self._closed_runs:
                        continue
                remaining = max(0, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(
                        self._pusher.close_transcript_session(run_id), timeout=remaining
                    )
                except BaseException as exc:
                    if not _permanent_transcript_error(exc):
                        raise
                with self._lock:
                    self._closed_runs.add(run_id)
            with self._lock:
                self._closed = True
            atexit.unregister(self._atexit_close)
        finally:
            thread = self._periodic_thread
            if thread is not None and thread is not threading.current_thread():
                await asyncio.to_thread(thread.join, min(max(timeout, 0), 0.25))


def _messages_fingerprint(messages: list[Message]) -> bytes:
    """Detect same-length history rewrites with fixed-size retained state."""
    projection = [
        {
            "role": message.role.value,
            "content": message.content,
            "tool_call_id": message.tool_call_id,
            "tool_calls": [
                {"id": call.id, "name": call.name, "arguments": call.arguments}
                for call in message.tool_calls
            ],
        }
        for message in messages
    ]
    try:
        encoded = json.dumps(
            projection, sort_keys=True, separators=(",", ":"), default=str
        ).encode()
    except Exception:
        encoded = repr(
            [(message.role.value, message.content, message.tool_call_id) for message in messages]
        ).encode()
    return hashlib.sha256(encoded).digest()


class RecordingBackend:
    def __init__(
        self, recorder: TranscriptRecorder, trace: TranscriptTrace, backend: Backend
    ) -> None:
        self._recorder, self._trace, self._backend = recorder, trace, backend
        self._seq = 0
        self._seen = 0
        self._fingerprint = b""
        self._has_fingerprint = False
        self._record_lock = threading.Lock()

    def complete(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> Response:
        with self._record_lock:
            previous_seen = self._seen
            changed = self._has_fingerprint and self._fingerprint != _messages_fingerprint(
                messages[:previous_seen]
            )
            start = 0 if len(messages) < previous_seen or changed else previous_seen
            self._seen = len(messages)
            self._fingerprint = _messages_fingerprint(messages)
            self._has_fingerprint = True
            for message in messages[start:]:
                if message.tool_calls:
                    for call in message.tool_calls:
                        self._seq += 1
                        self._recorder._record(
                            self._trace,
                            self._seq,
                            "agent",
                            "tool_call",
                            {"text": message.content, "arguments": call.arguments},
                            call.name,
                            call.id,
                        )
                    continue
                self._seq += 1
                role, kind = _role_kind(message.role.value)
                self._recorder._record(
                    self._trace,
                    self._seq,
                    role,
                    kind,
                    {"text": message.content, "tool_call_id": message.tool_call_id},
                    "",
                    message.tool_call_id,
                )
        response = (
            self._backend.complete(messages, tools=tools)
            if tools is not None
            else self._backend.complete(messages)
        )
        with self._record_lock:
            if response.reasoning:
                self._seq += 1
                self._recorder._record(
                    self._trace,
                    self._seq,
                    "reasoning",
                    "message",
                    {"text": response.reasoning},
                )
            if response.tool_calls:
                for call in response.tool_calls:
                    self._seq += 1
                    self._recorder._record(
                        self._trace,
                        self._seq,
                        "agent",
                        "tool_call",
                        {"text": response.content, "arguments": call.arguments},
                        call.name,
                        call.id,
                    )
            else:
                self._seq += 1
                self._recorder._record(
                    self._trace, self._seq, "agent", "message", {"text": response.content}
                )
        return response

    def supports_native_tool_calling(self) -> bool:
        return self._backend.supports_native_tool_calling()

    def model_name(self) -> str:
        return self._backend.model_name()

    def context_window_size(self) -> int:
        return self._backend.context_window_size()
