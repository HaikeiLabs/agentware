"""LangChain middleware that runs Agentware's guardrails on an agent's model and tools.

Needs the ``deepagents`` extra; import it through the package so a missing
extra names the install command.

Guardrails describe progress and response quality. They never authorize a call:
put :class:`AgentwareGuardrailsMiddleware` after ``AgentwareToolMiddleware`` in
the ``middleware`` list, so policy decides and audits first and guardrails only
see calls that policy allowed.
"""

from __future__ import annotations

import copy
import threading
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.tool import tool_call
from langgraph.config import get_config
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command
from pydantic import ValidationError

from haikeilabs.agentware.middleware.guardrails import (
    ErrorTracker,
    Nudge,
    ResponseValidator,
    StepEnforcer,
    ToolCall,
    retry_nudge,
    step_nudge,
)
from haikeilabs.agentware.middleware.guardrails.error_tracker import ErrorCategory
from haikeilabs.agentware.middleware.guardrails.nudge import prerequisite_nudge
from haikeilabs.agentware.middleware.inference import RetriesExhaustedError

from ._caller import CallerSource, resolve_caller
from ._policy import redact_builtin_payloads

#: StepEnforcer name for the model's final answer, whose prerequisite is the
#: terminal tool. Not a valid tool name, so it cannot collide with one.
_FINAL_ANSWER = "<final answer>"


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
    - ``terminal_tool`` must succeed in the session before the model may give a
      final answer. An agent that is not offered the tool is not held to it.
    - ``rescue_text_tool_calls`` turns tool calls written as text into real ones.
    - ``max_model_retries`` caps the retries of one model step.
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
    """Correct invalid model steps, enforce step order and stop repeated failures.

    After the model answers, a tool call written as text becomes a real one. A
    call to an unknown tool, or a final answer before ``terminal_tool`` has
    succeeded, is retried with a nudge. The nudge and the rejected answer are
    never written to agent state. ``RetriesExhaustedError`` ends the run when
    the retries are used up.

    Before a tool runs, a missing prerequisite or too many earlier errors
    returns an error ``ToolMessage`` to the model instead of running it. After
    it runs, a success completes the step and a failure is recorded. Exceptions
    are recorded and re-raised, so LangChain's error handling still applies.

    State lives in this instance, keyed by the caller's ``session_id`` or, when
    that is empty, the LangGraph ``thread_id``. A call with neither raises
    ``ValueError``: shared state would let one run satisfy another's steps.

    A callable ``caller`` gets the runtime of the hook that needs it: a
    ``ToolRuntime`` for tools, and for ``terminal_tool`` a ``Runtime``, which has
    ``context`` but no ``config``.
    """

    def __init__(self, config: GuardrailConfig, caller: CallerSource) -> None:
        super().__init__()
        self._config = config
        self._caller = caller
        self._steps = StepEnforcer()
        for tool, prerequisites in config.steps.items():
            self._steps.add_step(tool, list(prerequisites))
        if config.terminal_tool:
            self._steps.add_step(_FINAL_ANSWER, [config.terminal_tool])
        self._errors = ErrorTracker(config.max_errors_per_tool, config.error_window_minutes)
        # Parallel tool calls run on threads and neither guardrail is thread-safe.
        self._lock = threading.Lock()

    def for_subagent(self) -> AgentwareGuardrailsMiddleware:
        """Return a middleware for a subagent that shares this one's state.

        Completed steps and errors count for both agents. ``terminal_tool`` does
        not apply: a subagent's answer is not the run's final answer.
        """
        shared = copy.copy(self)
        shared._config = replace(self._config, terminal_tool=None)
        return shared

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        """Apply the model-side guardrails on the sync path."""
        attempt, retry = 1, request
        while True:
            reviewed = self._review(request, handler(retry), attempt)
            if isinstance(reviewed, ModelResponse):
                return reviewed
            attempt, retry = attempt + 1, self._retry(request, reviewed, attempt)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        """Apply the model-side guardrails on the async path."""
        attempt, retry = 1, request
        while True:
            reviewed = self._review(request, await handler(retry), attempt)
            if isinstance(reviewed, ModelResponse):
                return reviewed
            attempt, retry = attempt + 1, self._retry(request, reviewed, attempt)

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

    def _retry(self, request: ModelRequest[Any], nudge: Nudge, attempt: int) -> ModelRequest[Any]:
        """Return the original request plus ``nudge``, or raise when retries are used up."""
        if attempt > self._config.max_model_retries:
            raise RetriesExhaustedError(
                f"model step still invalid after {attempt} attempts ({nudge.kind.value})"
            )
        return request.override(messages=[*request.messages, HumanMessage(content=nudge.content)])

    def _review(
        self, request: ModelRequest[Any], response: ModelResponse[Any], attempt: int
    ) -> ModelResponse[Any] | Nudge:
        """Return the response to use, or the nudge to retry the model with."""
        message = next((m for m in reversed(response.result) if isinstance(m, AIMessage)), None)
        if message is None:
            return response
        offered = _tool_names(request.tools)
        validator = ResponseValidator(offered, self._config.rescue_text_tool_calls)

        # LangChain answers a structured-output call itself, with a ToolMessage
        # in the same response. That call is not one of the request's tools.
        answered = {m.tool_call_id for m in response.result if isinstance(m, ToolMessage)}
        pending = [call for call in message.tool_calls if call["id"] not in answered]
        if pending:
            calls = [ToolCall(tool=call["name"], args=call["args"]) for call in pending]
            return validator.validate_tool_calls(calls).nudge or response
        if response.structured_response is None:
            if answered:  # rejected structured output: LangChain asks the model again
                return response
            if rescued := _rescue(validator, str(message.text)):
                fixed = message.model_copy(update={"tool_calls": rescued})
                result = [fixed if m is message else m for m in response.result]
                return ModelResponse(result=result)
        return self._unfinished(request, offered, attempt) or response

    def _unfinished(
        self, request: ModelRequest[Any], offered: list[str], attempt: int
    ) -> Nudge | None:
        """Return a nudge when the model answered before the terminal tool succeeded."""
        terminal = self._config.terminal_tool
        if not terminal or terminal not in offered:
            return None
        session = self._session(request.runtime)
        with self._lock:
            finished, _ = self._steps.can_execute(session, _FINAL_ANSWER)
            _, missing = self._steps.can_execute(session, terminal)
        if finished:
            return None
        if missing:
            return step_nudge(terminal, missing, attempt)
        # Only the terminal tool itself is left. step_nudge would tell the model
        # not to call it.
        return retry_nudge("", [terminal])

    def _session(self, runtime: Any) -> str:
        """Return the key that separates this conversation's guardrail state."""
        session_id = resolve_caller(self._caller, runtime).session_id
        if session_id:
            return session_id
        # The model hook's Runtime has no config; the tool hook's ToolRuntime does.
        config = getattr(runtime, "config", None) or get_config()
        thread_id = config.get("configurable", {}).get("thread_id")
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


def _tool_names(tools: Sequence[Any]) -> list[str]:
    """Return the names of a model request's tools, which are objects or provider dicts."""
    names = []
    for tool in tools:
        if isinstance(tool, dict):
            name = tool.get("name") or tool.get("function", {}).get("name")
        else:
            name = tool.name
        if name:
            names.append(str(name))
    return names


def _rescue(validator: ResponseValidator, text: str) -> list[Any]:
    """Return the tool calls written in ``text``; empty when it is a final answer."""
    try:
        calls = validator.validate_text_response(text).tool_calls
    except TypeError:
        # The validator cannot look up a JSON "name" that is an object or list.
        # That is data in an answer, not a tool call.
        return []
    if not all(isinstance(call.args, dict) for call in calls):
        return []
    return [tool_call(name=c.tool, args=c.args, id=f"call_{uuid.uuid4().hex}") for c in calls]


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
