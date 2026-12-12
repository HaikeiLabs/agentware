"""LangChain middleware that runs Agentware's guardrails around an agent's tools.

Needs the ``deepagents`` extra; import it through the package so a missing
extra names the install command.

Guardrails describe progress and response quality. They never authorize a call:
put :class:`AgentwareGuardrailsMiddleware` after ``AgentwareToolMiddleware`` in
the ``middleware`` list, so policy decides and audits first and guardrails only
see calls that policy allowed.
"""

from __future__ import annotations

import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command
from pydantic import ValidationError

from haikeilabs.agentware.middleware.guardrails import ErrorTracker, StepEnforcer
from haikeilabs.agentware.middleware.guardrails.error_tracker import ErrorCategory
from haikeilabs.agentware.middleware.guardrails.nudge import prerequisite_nudge

from ._caller import CallerSource, resolve_caller
from ._policy import redact_builtin_payloads


@dataclass(frozen=True)
class GuardrailConfig:
    """Settings for :class:`AgentwareGuardrailsMiddleware`.

    Tool names are the model-facing ones (``read_file``, not
    ``deepagents.read_file``).

    - ``steps`` maps a tool to the tools that must succeed first in the session.
    - ``max_errors_per_tool`` failures of a tool in one session block it.
    - ``error_window_minutes`` is passed to :class:`ErrorTracker`, which drops
      older errors only while recording a new one. A blocked tool records none,
      so waiting does not by itself unblock it.

    ``terminal_tool``, ``rescue_text_tool_calls`` and ``max_model_retries``
    configure the model-side guardrails. The tool hooks do not read them.
    """

    steps: Mapping[str, Sequence[str]] = field(default_factory=dict)
    terminal_tool: str | None = None
    max_errors_per_tool: int = 3
    error_window_minutes: int = 5
    rescue_text_tool_calls: bool = True
    max_model_retries: int = 2

    def __post_init__(self) -> None:
        for tool, prerequisites in self.steps.items():
            if isinstance(prerequisites, str):
                raise ValueError(f"steps[{tool!r}] must be a sequence of tool names, not a string")
        if self.max_errors_per_tool < 1:
            raise ValueError("max_errors_per_tool must be at least 1")


# unused-ignore: without the extra installed the base class is Any.
class AgentwareGuardrailsMiddleware(AgentMiddleware):  # type: ignore[misc,type-arg,unused-ignore]
    """Enforce step order and stop repeated failures around tool calls.

    Before a tool runs, a missing prerequisite or too many earlier errors
    returns an error ``ToolMessage`` to the model instead of running it. After
    it runs, a success completes the step and a failure is recorded. Exceptions
    are recorded and re-raised, so LangChain's error handling still applies.

    State lives in this instance, keyed by the caller's ``session_id`` or, when
    that is empty, the LangGraph ``thread_id``. A call with neither raises
    ``ValueError``: shared state would let one run satisfy another's steps.
    """

    def __init__(self, config: GuardrailConfig, caller: CallerSource) -> None:
        super().__init__()
        self._caller = caller
        self._steps = StepEnforcer()
        for tool, prerequisites in config.steps.items():
            self._steps.add_step(tool, list(prerequisites))
        self._errors = ErrorTracker(config.max_errors_per_tool, config.error_window_minutes)
        # Parallel tool calls run on threads and neither guardrail is thread-safe.
        self._lock = threading.Lock()

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Apply the tool-side guardrails on the sync path."""
        session = self._session(request.runtime)
        if blocked := self._block(session, request):
            return blocked
        try:
            result = handler(request)
        except GraphBubbleUp:  # LangGraph control flow (an interrupt), not a failure
            raise
        except Exception as exc:
            self._record_error(session, request, exc, _categorise(exc))
            raise
        self._record_result(session, request, result)
        return result

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Apply the tool-side guardrails on the async path."""
        session = self._session(request.runtime)
        if blocked := self._block(session, request):
            return blocked
        try:
            result = await handler(request)
        except GraphBubbleUp:  # LangGraph control flow (an interrupt), not a failure
            raise
        except Exception as exc:
            self._record_error(session, request, exc, _categorise(exc))
            raise
        self._record_result(session, request, result)
        return result

    def _session(self, runtime: Any) -> str:
        """Return the key that separates this conversation's guardrail state."""
        session_id = resolve_caller(self._caller, runtime).session_id
        if session_id:
            return session_id
        thread_id = runtime.config.get("configurable", {}).get("thread_id")
        if not thread_id:
            raise ValueError(
                "guardrails need a session: set CallerContext.session_id "
                "or run the agent with a thread_id"
            )
        return str(thread_id)

    def _block(self, session: str, request: ToolCallRequest) -> ToolMessage | None:
        """Return the message for a call that must not run, or ``None`` to run it.

        A block is not recorded as a tool error: the tool never ran.
        """
        name = request.tool_call["name"]
        with self._lock:
            ready, missing = self._steps.can_execute(session, name)
            failing = self._errors.should_block_tool(session, name)
        if not ready:
            return _error_message(request, prerequisite_nudge(name, missing).content)
        if failing:
            return _error_message(
                request,
                f"Tool '{name}' is blocked in this session after repeated errors. "
                "Do not call it again; try another approach.",
            )
        return None

    def _record_result(
        self, session: str, request: ToolCallRequest, result: ToolMessage | Command[Any]
    ) -> None:
        """Complete the step on success, or record the error the tool returned."""
        error = _returned_error(request, result)
        if error is not None:
            self._record_error(session, request, RuntimeError(error), ErrorCategory.UNKNOWN)
            return
        with self._lock:
            self._steps.mark_step_complete(session, request.tool_call["name"])

    def _record_error(
        self, session: str, request: ToolCallRequest, exc: Exception, category: ErrorCategory
    ) -> None:
        name = request.tool_call["name"]
        # The tracker keeps the arguments in memory; do not keep file contents.
        args = redact_builtin_payloads(name, request.tool_call["args"])
        with self._lock:
            self._errors.record_error(session, name, args, exc, category)


def _categorise(exc: Exception) -> ErrorCategory:
    """Map an exception to an error category.

    LangChain turns a tool's own ``ValidationError`` into an error message, so
    ``INVALID_ARGS`` only covers one raised by middleware inside this one.
    """
    if isinstance(exc, PermissionError):
        return ErrorCategory.PERMISSION
    if isinstance(exc, TimeoutError):
        return ErrorCategory.TIMEOUT
    if isinstance(exc, ValidationError):
        return ErrorCategory.INVALID_ARGS
    return ErrorCategory.UNKNOWN


def _returned_error(request: ToolCallRequest, result: ToolMessage | Command[Any]) -> str | None:
    """Return the error text when a tool reported failure in its result, else ``None``.

    A tool may return a ``Command`` whose state update carries its
    ``ToolMessage`` (``task`` does), so look there too.
    """
    messages: Sequence[Any] = [result]
    if isinstance(result, Command):
        update = result.update
        messages = update.get("messages", []) if isinstance(update, dict) else []
        if not isinstance(messages, (list, tuple)):  # a single message, or an Overwrite
            messages = [messages]
    for message in messages:
        if (
            isinstance(message, ToolMessage)
            and message.tool_call_id == request.tool_call["id"]
            and message.status == "error"
        ):
            return str(message.content)
    return None


def _error_message(request: ToolCallRequest, content: str) -> ToolMessage:
    return ToolMessage(
        content=content,
        tool_call_id=request.tool_call["id"] or "",
        name=request.tool_call["name"],
        status="error",
    )


__all__ = ["AgentwareGuardrailsMiddleware", "GuardrailConfig"]
