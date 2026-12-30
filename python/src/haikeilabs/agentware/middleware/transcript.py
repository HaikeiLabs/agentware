"""Bounded Agentware transcript capture for the authenticated kei-proxy socket."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import uuid
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from haikeilabs.agentware.llm.backend import Backend
    from haikeilabs.agentware.llm.request import Message, ToolDefinition
    from haikeilabs.agentware.llm.response import Response

DEFAULT_TRANSCRIPT_BUFFER_BYTES = 8 * 1024 * 1024
MAX_TRANSCRIPT_REQUEST_BYTES = 1024 * 1024


class TranscriptPusher(Protocol):
    async def push_transcript_records(
        self, agent_run_id: str, records: list[dict[str, Any]]
    ) -> None: ...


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
        self._flush_lock = asyncio.Lock()
        self._queue: list[tuple[str, dict[str, Any], int]] = []
        self._used = 0
        self._overflow = 0
        self._overflow_counts: dict[str, int] = {}
        self._warned = False
        self._closed = False

    def wrap(self, trace: TranscriptTrace, backend: Backend) -> RecordingBackend:
        trace.validate()
        if backend is None:
            raise ValueError("transcript recorder requires an inference backend")
        return RecordingBackend(self, trace, backend)

    def _drop(self, reason: str, count: int = 1) -> None:
        self._overflow += count
        self._overflow_counts[reason] = self._overflow_counts.get(reason, 0) + count

    def _record(
        self, trace: TranscriptTrace, seq: int, role: str, kind: str, native: dict[str, Any]
    ) -> None:
        if self._max_bytes == 0:
            return
        with self._lock:
            if self._closed:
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
                    "native": _safe(native),
                }
                encoded = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
            except Exception:
                self._drop("encoding_error")
                return
            size = len(encoded.encode()) + 1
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
            self._queue.append((trace.agent_run_id, record, size))
            self._used += size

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
            async with self._flush_lock:
                await self._flush_transcript_once()

        if timeout is None:
            await locked_flush()
        else:
            await asyncio.wait_for(locked_flush(), timeout=max(0, timeout))

    async def _flush_transcript_once(self) -> None:
        async def flush() -> None:
            while True:
                with self._lock:
                    if not self._queue:
                        return
                    run_id = self._queue[0][0]
                    batch: list[dict[str, Any]] = []
                    total = 0
                    batch_entries = []
                    for queued_run, record, size in self._queue:
                        if (
                            queued_run != run_id
                            or total + size > MAX_TRANSCRIPT_REQUEST_BYTES - 256
                        ):
                            break
                        batch.append(record)
                        batch_entries.append((queued_run, record, size))
                        total += size
                    if not batch:
                        _, _, size = self._queue.pop(0)
                        self._used -= size
                        self._drop("request_too_large")
                        continue
                    del self._queue[: len(batch_entries)]
                try:
                    await self._pusher.push_transcript_records(run_id, batch)
                except BaseException as exc:
                    status = getattr(exc, "status_code", 0)
                    with self._lock:
                        if status in (400, 413):
                            self._used -= total
                            self._drop("permanent_rejection", len(batch_entries))
                            continue
                        self._queue[0:0] = batch_entries
                        should_warn = not self._warned
                        self._warned = True
                    if should_warn:
                        self._logger.warning(
                            "transcript capture off: no Kei runtime reachable; call flush_transcript() to send later"
                        )
                    raise
                with self._lock:
                    self._used -= total
                    self._warned = False

        await flush()

    async def close(self, timeout: float = 5.0) -> None:
        error: BaseException | None = None
        try:
            await self.flush_transcript(timeout)
        except BaseException as exc:
            error = exc
        with self._lock:
            self._closed = True
            if self._queue:
                self._drop(
                    "shutdown_deadline" if error is not None else "shutdown_unflushed",
                    len(self._queue),
                )
                self._queue.clear()
                self._used = 0
        if error is not None:
            raise error


class RecordingBackend:
    def __init__(
        self, recorder: TranscriptRecorder, trace: TranscriptTrace, backend: Backend
    ) -> None:
        self._recorder, self._trace, self._backend = recorder, trace, backend
        self._seq = 0
        self._seen = 0
        self._record_lock = threading.Lock()

    def complete(
        self, messages: list[Message], tools: list[ToolDefinition] | None = None
    ) -> Response:
        with self._record_lock:
            start = 0 if len(messages) < self._seen else self._seen
            self._seen = len(messages)
            for message in messages[start:]:
                self._seq += 1
                role, kind = _role_kind(message.role.value, bool(message.tool_calls))
                self._recorder._record(
                    self._trace,
                    self._seq,
                    role,
                    kind,
                    {
                        "text": message.content,
                        "tool_call_id": message.tool_call_id,
                        "tool_calls": message.tool_calls,
                    },
                )
        response = (
            self._backend.complete(messages, tools=tools)
            if tools is not None
            else self._backend.complete(messages)
        )
        with self._record_lock:
            self._seq += 1
            role, kind = _role_kind("assistant", bool(response.tool_calls))
            self._recorder._record(
                self._trace,
                self._seq,
                role,
                kind,
                {
                    "text": response.content,
                    "tool_calls": response.tool_calls,
                },
            )
        return response

    def supports_native_tool_calling(self) -> bool:
        return self._backend.supports_native_tool_calling()

    def model_name(self) -> str:
        return self._backend.model_name()

    def context_window_size(self) -> int:
        return self._backend.context_window_size()
