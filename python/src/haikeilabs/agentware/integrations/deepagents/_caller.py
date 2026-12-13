"""Caller resolution and the delegation context variable.

No deepagents or langchain import here: this module runs with the core package
alone (the tests do too).

The governance middleware resolves a caller per tool call in two steps:

1. When a parent ``task`` call allowed its subagent, it ran the handler inside
   :func:`delegated`, which sets a :class:`contextvars.ContextVar` to the
   delegating caller's delegated context. The subagent's own middleware finds
   that variable with :func:`current_delegated` and keeps the human identity,
   ``parent_span`` and ``delegation_depth`` from it.
2. Otherwise the caller comes from the configured source: a fixed
   :class:`~haikeilabs.agentware.middleware.types.CallerContext` or a callable
   that receives the LangGraph ``runtime`` (so a harness can read identity from
   the runtime context).

A resolved caller with an empty ``invoking_subject`` is refused with
:class:`MissingCallerError`; governance fails closed on missing identity.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from haikeilabs.agentware.middleware.types import CallerContext

# The caller the currently-running subagent inherited from its delegating
# ``task`` call. Set by delegated(); read by resolve_caller() inside the
# subagent. None outside a delegated block.
_delegated_caller: ContextVar[CallerContext | None] = ContextVar(
    "agentware_deepagents_caller", default=None
)

#: Where a caller comes from when no delegation is in effect: either a fixed
#: :class:`~haikeilabs.agentware.middleware.types.CallerContext` or a callable
#: that receives the LangGraph ``runtime`` and returns one.
CallerSource = CallerContext | Callable[[Any], CallerContext]


class MissingCallerError(ValueError):
    """Raised when no caller with an ``invoking_subject`` can be resolved.

    Governance fails closed: a tool call without a human identity is never
    evaluated by policy, it is denied (reason code ``missing_identity``).
    """


def current_delegated() -> CallerContext | None:
    """Return the delegated caller set by an enclosing :func:`delegated` block.

    ``None`` outside one. Context variables follow ``asyncio`` tasks and are
    copied into worker threads started with ``contextvars.copy_context()``, so
    a subagent running in either place still sees its delegating caller.
    """
    return _delegated_caller.get()


@contextmanager
def delegated(caller: CallerContext, *, subagent: str) -> Iterator[CallerContext]:
    """Run ``handler`` with ``caller.delegate(...)`` installed as the current caller.

    This is what the governance middleware wraps an allowed ``task`` tool call
    in: the subagent's own middleware resolves its caller from the variable and
    every subagent tool call carries the human ``invoking_subject``,
    ``parent_span`` (the ``task`` call's span), ``delegation_depth + 1`` and
    ``metadata["subagent"] = subagent``. The variable is reset on exit, also
    when the body raises.

    ``caller.delegate()`` copies metadata and refuses to overwrite
    ``invoking_subject``, so delegation cannot lose the human identity.
    """
    child = caller.delegate(metadata={**caller.metadata, "subagent": subagent})
    token = _delegated_caller.set(child)
    try:
        yield child
    finally:
        _delegated_caller.reset(token)


def resolve_caller(source: CallerSource, runtime: Any = None) -> CallerContext:
    """Resolve the caller for one tool call.

    The delegated variable wins when a parent ``task`` call set one; otherwise
    ``source`` supplies the caller — a fixed :class:`CallerContext` or a
    callable receiving ``runtime``. A resolved caller with an empty
    ``invoking_subject`` raises :class:`MissingCallerError`.

    ``trusted`` is copied, never promoted: resolution adds no trust.
    """
    caller = current_delegated()
    if caller is None:
        if callable(source):
            caller = source(runtime)
        else:
            caller = source
    if not caller.invoking_subject:
        raise MissingCallerError("caller has no invoking_subject; governance fails closed")
    return caller


def call_caller(base: CallerContext, *, tool_call_id: str, agent_name: str) -> CallerContext:
    """Specialise ``base`` for one tool call.

    The span becomes the model's tool call id (a fresh ``uuid4`` when the model
    sent none), so the audit record and the tool call share one correlation id;
    ``framework`` is set to ``"deepagents"``; ``metadata["agent_name"]`` names
    the agent or subagent making the call. The base context is not mutated, and
    ``trusted`` is copied unchanged.
    """
    span_id = tool_call_id or str(uuid.uuid4())
    return replace(
        base,
        span_id=span_id,
        framework="deepagents",
        metadata={**base.metadata, "agent_name": agent_name},
    )
