"""LangChain middleware that governs every tool call of one agent.

Needs the ``deepagents`` extra; import it through the package
(``from haikeilabs.agentware.integrations.deepagents import
AgentwareToolMiddleware``) so a missing extra names the install command.

This module only adapts LangChain's tool-call hooks. Deciding, auditing and the
deny text live in ``_policy`` (:class:`ToolGate`); caller resolution and the
delegation context variable live in ``_caller``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from haikeilabs.agentware.middleware.audit import Auditor
from haikeilabs.agentware.middleware.policy import PolicyEvaluator
from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision

from ._caller import CallerSource, call_caller, delegated, resolve_caller
from ._policy import (
    AuditArgsSanitizer,
    OnDeny,
    ToolGate,
    deny_text,
    redact_builtin_payloads,
)

#: The Deep Agents built-in that starts a subagent.
_TASK_TOOL = "task"


@dataclass(frozen=True)
class GovernanceConfig:
    """What :class:`AgentwareToolMiddleware` needs to govern one agent.

    There is no allow-all flag: ``evaluator=None`` raises ``ValueError``.

    ``caller`` is a fixed :class:`CallerContext` or a callable receiving the
    LangGraph runtime (``request.runtime``). ``agent_name`` is recorded in the
    caller's ``metadata["agent_name"]``. ``audit_args`` sanitizes arguments
    before they are audited. ``on_deny`` receives the full decision, including
    any one-time enrollment or connect URL, so the harness can deliver it to
    the human privately. Under ``ainvoke`` the evaluator, the auditor and
    ``on_deny`` run on a worker thread, not on the event loop.
    """

    evaluator: PolicyEvaluator
    auditor: Auditor
    caller: CallerSource
    agent_name: str = "main"
    audit_args: AuditArgsSanitizer = redact_builtin_payloads
    on_deny: OnDeny | None = None

    def __post_init__(self) -> None:
        if self.evaluator is None:
            raise ValueError(
                "GovernanceConfig requires a policy evaluator; "
                "governance fails closed with no allow-all mode"
            )


# unused-ignore: without the extra installed the base class is Any.
class AgentwareToolMiddleware(AgentMiddleware):  # type: ignore[misc,type-arg,unused-ignore]
    """Decide and audit every tool call of one agent before it runs.

    - ALLOW runs the tool.
    - FILTER runs it with ``decision.redacted_args`` merged over the model's
      arguments.
    - DENY does not run it. The model gets an error ``ToolMessage`` with the
      fixed :func:`deny_text`, so it can choose another path.

    An allowed ``task`` call runs inside :func:`delegated`, so the subagent's
    tool calls keep the human ``invoking_subject``.

    Put this first in ``middleware`` so policy is the outermost wrapper.

    .. warning::
        This governs only the agent it is attached to. Deep Agents does not
        pass it on to subagents: their tool calls run **ungoverned** unless
        each subagent spec carries its own ``middleware.for_subagent(name)``.
    """

    def __init__(self, config: GovernanceConfig) -> None:
        super().__init__()
        self._config = config
        self._gate = ToolGate(
            config.evaluator,
            config.auditor,
            audit_args=config.audit_args,
            on_deny=config.on_deny,
        )

    def for_subagent(self, name: str) -> AgentwareToolMiddleware:
        """Return a middleware with the same governance for the subagent ``name``."""
        return type(self)(replace(self._config, agent_name=name))

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Govern one tool call on the sync path."""
        name, args, caller = self._describe(request)
        decision = self._gate.decide(name, args, caller)
        if not _permits(decision):
            return _deny_message(request, decision)
        request = _apply_filter(request, args, decision)
        with _delegation(request, caller):
            return handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Govern one tool call on the async path."""
        name, args, caller = self._describe(request)
        # Evaluators are synchronous and may do I/O; keep them off the event loop.
        decision = await asyncio.to_thread(self._gate.decide, name, args, caller)
        if not _permits(decision):
            return _deny_message(request, decision)
        request = _apply_filter(request, args, decision)
        with _delegation(request, caller):
            return await handler(request)

    def _describe(self, request: ToolCallRequest) -> tuple[str, dict[str, Any], CallerContext]:
        """Return the model-facing tool name, its arguments and the caller for this call."""
        call = request.tool_call
        caller = call_caller(
            self._base_caller(request.runtime),
            tool_call_id=call["id"] or "",
            agent_name=self._config.agent_name,
        )
        return call["name"], dict(call["args"]), caller

    def _base_caller(self, runtime: Any) -> CallerContext:
        """Resolve the caller; on failure return one without an identity.

        The gate denies and audits a caller with no ``invoking_subject``
        (``missing_identity``), so a failed lookup is a recorded deny rather
        than an exception that ends the run without an audit record.
        """
        source = self._config.caller
        try:
            return resolve_caller(source, runtime)
        except Exception:  # noqa: BLE001 - fail closed on any caller-source error
            fixed = source if isinstance(source, CallerContext) else CallerContext()
            return replace(fixed, invoking_subject="")


def _permits(decision: Decision) -> bool:
    """Only an explicit ALLOW or FILTER runs the tool."""
    return decision.action in (Action.ALLOW, Action.FILTER)


def _deny_message(request: ToolCallRequest, decision: Decision) -> ToolMessage:
    name = request.tool_call["name"]
    return ToolMessage(
        content=deny_text(name, decision),
        tool_call_id=request.tool_call["id"] or "",
        name=name,
        status="error",
    )


def _apply_filter(
    request: ToolCallRequest, args: dict[str, Any], decision: Decision
) -> ToolCallRequest:
    """Merge a FILTER decision's redacted arguments over the model's arguments."""
    if decision.action != Action.FILTER or not decision.redacted_args:
        return request
    merged = {**args, **decision.redacted_args}
    return request.override(tool_call={**request.tool_call, "args": merged})


def _delegation(request: ToolCallRequest, caller: CallerContext) -> AbstractContextManager[Any]:
    """Return the context the tool runs in: ``delegated`` for ``task``, else a no-op.

    Takes the request after filtering, so the recorded subagent is the one that
    actually starts.
    """
    if request.tool_call["name"] != _TASK_TOOL:
        return nullcontext()
    return delegated(caller, subagent=str(request.tool_call["args"].get("subagent_type", "")))


__all__ = ["AgentwareToolMiddleware", "GovernanceConfig"]
