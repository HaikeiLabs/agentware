"""Tests for the tool-side guardrails on a real LangChain agent (DZ6).

Every behaviour runs through both ``invoke`` and ``ainvoke``: the sync and
async hooks are separate code.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

pytest.importorskip("langchain", reason="langchain is not installed")

from langchain.agents import create_agent  # noqa: E402
from langchain.agents.middleware import AgentMiddleware  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402
from pydantic import TypeAdapter, ValidationError  # noqa: E402

from haikeilabs.agentware.integrations.deepagents import (  # noqa: E402
    AgentwareGuardrailsMiddleware,
    AgentwareToolMiddleware,
    GovernanceConfig,
    GuardrailConfig,
)
from haikeilabs.agentware.middleware.audit import AuditFilter, InMemoryAuditor  # noqa: E402
from haikeilabs.agentware.middleware.guardrails.error_tracker import ErrorCategory  # noqa: E402
from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision  # noqa: E402

from .fakes import RecordingEvaluator, ScriptedChatModel  # noqa: E402

HUMAN = CallerContext(user_id="agent", invoking_subject="U_HUMAN", session_id="S1")
NO_SESSION = CallerContext(user_id="agent", invoking_subject="U_HUMAN")
PUBLISH_NEEDS_LOOKUP = GuardrailConfig(steps={"publish": ["lookup"]})

Run = Callable[..., list[ToolMessage]]


@pytest.fixture(params=["invoke", "ainvoke"])
def run(request: pytest.FixtureRequest) -> Run:
    """Call the named tools one per model turn; return their tool messages."""

    def _run(
        middleware: list[Any],
        tools: list[Any],
        *names: str,
        thread_id: str | None = None,
    ) -> list[ToolMessage]:
        turns = [
            AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": f"call-{i}"}])
            for i, name in enumerate(names)
        ]
        agent = create_agent(
            ScriptedChatModel([*turns, AIMessage(content="done")]),
            tools=tools,
            middleware=middleware,
        )
        inputs = {"messages": [("user", "go")]}
        config = {"configurable": {"thread_id": thread_id}} if thread_id else {}
        if request.param == "invoke":
            state = agent.invoke(inputs, config)
        else:
            state = asyncio.run(agent.ainvoke(inputs, config))
        return [m for m in state["messages"] if isinstance(m, ToolMessage)]

    return _run


class Tools:
    """``lookup`` and ``publish``; ``lookup`` raises ``error`` or returns ``result`` when set."""

    def __init__(self, error: Exception | None = None, result: Any = "found") -> None:
        self.error = error
        self.result = result
        self.ran: list[str] = []

        @tool
        def lookup() -> Any:
            """Look something up."""
            self.ran.append("lookup")
            if self.error is not None:
                raise self.error
            return self.result

        @tool
        def publish() -> str:
            """Publish the answer."""
            self.ran.append("publish")
            return "published"

        self.all = [lookup, publish]


def _statuses(messages: list[ToolMessage]) -> list[str]:
    return [m.status for m in messages]


def _failed(call_id: str = "call-0") -> ToolMessage:
    return ToolMessage(content="backend down", tool_call_id=call_id, status="error")


def test_missing_prerequisite_blocks_until_it_is_satisfied(run: Run):
    tools = Tools()
    guardrails = AgentwareGuardrailsMiddleware(PUBLISH_NEEDS_LOOKUP, HUMAN)

    messages = run([guardrails], tools.all, "publish", "lookup", "publish")

    assert tools.ran == ["lookup", "publish"]
    assert _statuses(messages) == ["error", "success", "success"]
    assert messages[0].content == (
        "You cannot call publish yet. You must first call: lookup. Call the prerequisite tool now."
    )
    assert messages[0].tool_call_id == "call-0"


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(_failed(), id="tool-message"),
        pytest.param(Command(update={"messages": [_failed()]}), id="command"),
    ],
)
def test_a_returned_error_does_not_complete_the_step(run: Run, result: Any):
    tools = Tools(result=result)
    guardrails = AgentwareGuardrailsMiddleware(PUBLISH_NEEDS_LOOKUP, HUMAN)

    messages = run([guardrails], tools.all, "lookup", "publish")

    assert tools.ran == ["lookup"]
    assert "must first call: lookup" in messages[1].content
    (error,) = guardrails._errors.get_recent_errors("S1")
    assert error.tool == "lookup"
    assert error.message == "backend down"


def test_a_successful_command_completes_the_step(run: Run):
    found = ToolMessage(content="found", tool_call_id="call-0")
    tools = Tools(result=Command(update={"messages": [found]}))
    guardrails = AgentwareGuardrailsMiddleware(PUBLISH_NEEDS_LOOKUP, HUMAN)

    run([guardrails], tools.all, "lookup", "publish")

    assert tools.ran == ["lookup", "publish"]


def test_tool_is_blocked_after_repeated_errors(run: Run):
    tools = Tools(error=RuntimeError("backend down"))
    guardrails = AgentwareGuardrailsMiddleware(GuardrailConfig(max_errors_per_tool=2), HUMAN)

    for _ in range(2):
        with pytest.raises(RuntimeError, match="backend down"):
            run([guardrails], tools.all, "lookup")
    messages = run([guardrails], tools.all, "lookup", "lookup", "publish")

    assert tools.ran == ["lookup", "lookup", "publish"]
    assert _statuses(messages) == ["error", "error", "success"]
    assert "blocked in this session after repeated errors" in messages[0].content
    # A block is not itself an error.
    assert guardrails._errors.get_error_count("S1", "lookup") == 2


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (PermissionError("no"), ErrorCategory.PERMISSION),
        (TimeoutError("slow"), ErrorCategory.TIMEOUT),
        (KeyError("other"), ErrorCategory.UNKNOWN),
    ],
    ids=lambda value: value.value if isinstance(value, ErrorCategory) else type(value).__name__,
)
def test_exception_is_recorded_and_re_raised(run: Run, error: Exception, category: ErrorCategory):
    tools = Tools(error=error)
    guardrails = AgentwareGuardrailsMiddleware(GuardrailConfig(), HUMAN)

    with pytest.raises(type(error)) as raised:
        run([guardrails], tools.all, "lookup")

    assert raised.value is error
    (recorded,) = guardrails._errors.get_recent_errors("S1")
    assert recorded.category is category
    assert recorded.tool == "lookup"


def test_validation_error_from_an_inner_middleware_is_invalid_args(run: Run):
    class Validating(AgentMiddleware):
        def wrap_tool_call(self, request: Any, handler: Any) -> Any:
            return TypeAdapter(int).validate_python("x")

        async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
            return TypeAdapter(int).validate_python("x")

    guardrails = AgentwareGuardrailsMiddleware(GuardrailConfig(), HUMAN)

    with pytest.raises(ValidationError):
        run([guardrails, Validating()], Tools().all, "lookup")

    (recorded,) = guardrails._errors.get_recent_errors("S1")
    assert recorded.category is ErrorCategory.INVALID_ARGS


def test_arguments_langchain_rejects_are_recorded_as_a_returned_error(run: Run):
    """LangChain turns the ValidationError into an error message before we see it."""

    @tool
    def lookup(query: str) -> str:
        """Look something up."""
        raise AssertionError("must not run without its argument")

    guardrails = AgentwareGuardrailsMiddleware(GuardrailConfig(), HUMAN)

    assert _statuses(run([guardrails], [lookup], "lookup")) == ["error"]

    (recorded,) = guardrails._errors.get_recent_errors("S1")
    assert recorded.category is ErrorCategory.UNKNOWN


@pytest.mark.parametrize("use_async", [False, True], ids=["invoke", "ainvoke"])
def test_an_interrupt_is_neither_an_error_nor_a_completed_step(use_async: bool):
    @tool
    def lookup() -> str:
        """Ask a person."""
        return str(interrupt("approve?"))

    guardrails = AgentwareGuardrailsMiddleware(PUBLISH_NEEDS_LOOKUP, HUMAN)
    call = AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "call-0"}])
    agent = create_agent(
        ScriptedChatModel([call, AIMessage(content="done")]),
        tools=[lookup],
        middleware=[guardrails],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "T1"}}

    def step(value: Any) -> dict[str, Any]:
        if use_async:
            return asyncio.run(agent.ainvoke(value, config))
        return agent.invoke(value, config)

    paused = step({"messages": [("user", "go")]})
    assert paused["__interrupt__"]
    assert guardrails._errors.get_recent_errors("S1") == []
    assert guardrails._steps.can_execute("S1", "publish") == (False, ["lookup"])

    step(Command(resume="yes"))
    assert guardrails._steps.can_execute("S1", "publish") == (True, [])


def test_sessions_do_not_share_state(run: Run):
    tools = Tools()
    session = ["A"]

    def caller(runtime: Any) -> CallerContext:
        return CallerContext(invoking_subject="U_HUMAN", session_id=session[0])

    guardrails = AgentwareGuardrailsMiddleware(PUBLISH_NEEDS_LOOKUP, caller)
    run([guardrails], tools.all, "lookup")
    session[0] = "B"

    assert _statuses(run([guardrails], tools.all, "publish")) == ["error"]


def test_thread_id_is_the_session_when_the_caller_has_none(run: Run):
    tools = Tools()
    guardrails = AgentwareGuardrailsMiddleware(PUBLISH_NEEDS_LOOKUP, NO_SESSION)

    run([guardrails], tools.all, "lookup", thread_id="T1")

    assert _statuses(run([guardrails], tools.all, "publish", thread_id="T2")) == ["error"]
    assert _statuses(run([guardrails], tools.all, "publish", thread_id="T1")) == ["success"]


def test_no_session_and_no_thread_raises(run: Run):
    tools = Tools()
    guardrails = AgentwareGuardrailsMiddleware(GuardrailConfig(), NO_SESSION)

    with pytest.raises(ValueError, match="guardrails need a session"):
        run([guardrails], tools.all, "lookup")

    assert tools.ran == []


def test_policy_decides_before_guardrails(run: Run):
    """A policy deny neither completes a step nor counts as a tool error."""
    tools, auditor = Tools(), InMemoryAuditor()
    evaluator = RecordingEvaluator({"publish": Decision(action=Action.ALLOW)})  # lookup: deny
    governance = AgentwareToolMiddleware(GovernanceConfig(evaluator, auditor, HUMAN))
    guardrails = AgentwareGuardrailsMiddleware(PUBLISH_NEEDS_LOOKUP, HUMAN)

    messages = run([governance, guardrails], tools.all, "lookup", "publish")

    assert tools.ran == []
    assert "denied by policy" in messages[0].content
    assert "must first call: lookup" in messages[1].content
    assert guardrails._errors.get_recent_errors("S1") == []
    # The call guardrails blocked was still decided and audited.
    assert [r.tool_name for r in auditor.query(AuditFilter())] == ["lookup", "publish"]


def test_config_rejects_values_that_would_block_every_call():
    with pytest.raises(ValueError, match="sequence of tool names"):
        GuardrailConfig(steps={"publish": "lookup"})
    with pytest.raises(ValueError, match="at least 1"):
        GuardrailConfig(max_errors_per_tool=0)
