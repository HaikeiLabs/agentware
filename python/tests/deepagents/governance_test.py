"""Tests for AgentwareToolMiddleware on a real LangChain agent (DZ5).

Every behaviour runs through both ``invoke`` and ``ainvoke``: the sync and
async hooks are separate code.
"""

import asyncio
import threading
from collections.abc import Callable
from typing import Any

import pytest

pytest.importorskip("langchain", reason="langchain is not installed")

from langchain.agents import create_agent  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import BaseTool, tool  # noqa: E402

from haikeilabs.agentware.integrations.deepagents import (  # noqa: E402
    AgentwareToolMiddleware,
    GovernanceConfig,
    current_delegated,
)
from haikeilabs.agentware.middleware.audit import (  # noqa: E402
    AuditFilter,
    AuditRecord,
    InMemoryAuditor,
)
from haikeilabs.agentware.middleware.types import (  # noqa: E402
    Action,
    CallerContext,
    Decision,
)

from .fakes import RaisingEvaluator, RecordingEvaluator, ScriptedChatModel  # noqa: E402

HUMAN = CallerContext(user_id="agent", invoking_subject="U_HUMAN", session_id="S1")
ALLOW = Decision(action=Action.ALLOW)

Run = Callable[[Any], dict[str, Any]]


@pytest.fixture(params=["invoke", "ainvoke"])
def run(request: pytest.FixtureRequest) -> Run:
    """Run an agent to completion through the sync or the async path."""
    inputs = {"messages": [("user", "go")]}
    if request.param == "invoke":
        return lambda agent: agent.invoke(inputs)
    return lambda agent: asyncio.run(agent.ainvoke(inputs))


class Lookup:
    """A custom tool that records the arguments its body ran with."""

    def __init__(self) -> None:
        self.ran_with: list[dict[str, Any]] = []

        @tool
        def lookup(query: str, token: str = "") -> str:
            """Look something up."""
            self.ran_with.append({"query": query, "token": token})
            return f"result for {query}"

        self.tool = lookup


def _call(name: str, args: dict[str, Any], call_id: str = "call-1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _agent(tool_: BaseTool, middleware: AgentwareToolMiddleware, call: AIMessage) -> Any:
    model = ScriptedChatModel([call, AIMessage(content="done")])
    return create_agent(model, tools=[tool_], middleware=[middleware])


def _middleware(
    evaluator: Any, auditor: InMemoryAuditor, caller: Any = HUMAN, **config: Any
) -> AgentwareToolMiddleware:
    return AgentwareToolMiddleware(GovernanceConfig(evaluator, auditor, caller, **config))


def _tool_message(state: dict[str, Any]) -> ToolMessage:
    (message,) = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    return message


def _only_record(auditor: InMemoryAuditor) -> AuditRecord:
    (record,) = auditor.query(AuditFilter())
    return record


def test_evaluator_none_raises():
    with pytest.raises(ValueError, match="fails closed"):
        GovernanceConfig(evaluator=None, auditor=InMemoryAuditor(), caller=HUMAN)  # type: ignore[arg-type]


def test_allow_runs_the_tool_and_audits_once(run: Run):
    lookup, auditor = Lookup(), InMemoryAuditor()
    evaluator = RecordingEvaluator({"lookup": ALLOW})

    state = run(
        _agent(lookup.tool, _middleware(evaluator, auditor), _call("lookup", {"query": "x"}))
    )

    assert lookup.ran_with == [{"query": "x", "token": ""}]
    message = _tool_message(state)
    assert message.status == "success"
    assert message.content == "result for x"

    ((name, args, caller),) = evaluator.calls
    assert (name, args) == ("lookup", {"query": "x"})
    assert caller.span_id == "call-1"
    assert caller.framework == "deepagents"
    assert caller.metadata["agent_name"] == "main"
    assert caller.trusted is False

    record = _only_record(auditor)
    assert record.tool_name == "lookup"
    assert record.decision.action is Action.ALLOW
    assert record.invoking_subject == "U_HUMAN"
    assert record.session_id == "S1"
    assert record.framework == "deepagents"


def test_deny_returns_an_error_message_and_never_runs_the_tool(run: Run):
    lookup, auditor = Lookup(), InMemoryAuditor()
    decision = Decision(
        action=Action.DENY,
        reason="enroll at https://example.test/one-time",
        reason_code="policy_deny",
        hint="Ask an admin.",
        connect={"url": "https://example.test/connect"},
    )
    denied: list[tuple[Decision, CallerContext]] = []
    middleware = _middleware(
        RecordingEvaluator({"lookup": decision}),
        auditor,
        on_deny=lambda d, c: denied.append((d, c)),
    )

    state = run(_agent(lookup.tool, middleware, _call("lookup", {"query": "x"})))

    assert lookup.ran_with == []
    message = _tool_message(state)
    assert message.status == "error"
    assert message.name == "lookup"
    assert message.tool_call_id == "call-1"
    assert message.content == "Tool call 'lookup' was denied by policy (policy_deny). Ask an admin."
    # The run continues: the model gets to answer after the deny.
    assert state["messages"][-1].content == "done"

    assert _only_record(auditor).decision.action is Action.DENY
    ((seen, caller),) = denied
    assert seen is decision
    assert caller.invoking_subject == "U_HUMAN"


def test_filter_merges_the_redacted_arguments(run: Run):
    lookup, auditor = Lookup(), InMemoryAuditor()
    decision = Decision(action=Action.FILTER, redacted_args={"token": "[REDACTED]"})
    middleware = _middleware(RecordingEvaluator({"lookup": decision}), auditor)

    state = run(_agent(lookup.tool, middleware, _call("lookup", {"query": "x", "token": "s3cret"})))

    assert lookup.ran_with == [{"query": "x", "token": "[REDACTED]"}]
    assert _tool_message(state).status == "success"
    assert _only_record(auditor).decision.action is Action.FILTER


def test_raising_evaluator_denies(run: Run):
    lookup, auditor = Lookup(), InMemoryAuditor()
    middleware = _middleware(RaisingEvaluator(), auditor)

    state = run(_agent(lookup.tool, middleware, _call("lookup", {"query": "x"})))

    assert lookup.ran_with == []
    message = _tool_message(state)
    assert message.status == "error"
    assert "evaluator_error" in message.content
    assert "unreachable" not in message.content
    assert _only_record(auditor).decision.reason_code == "evaluator_error"


def _broken_source(runtime: Any) -> CallerContext:
    raise KeyError("no user in runtime context")


@pytest.mark.parametrize(
    "caller",
    [
        pytest.param(CallerContext(user_id="agent", session_id="S1"), id="fixed"),
        pytest.param(lambda runtime: CallerContext(user_id="agent"), id="callable"),
        pytest.param(_broken_source, id="raising-callable"),
        pytest.param(lambda runtime: None, id="none"),
    ],
)
def test_missing_identity_denies_without_evaluating(run: Run, caller: Any):
    lookup, auditor = Lookup(), InMemoryAuditor()
    evaluator = RecordingEvaluator({"lookup": ALLOW})

    state = run(
        _agent(
            lookup.tool, _middleware(evaluator, auditor, caller), _call("lookup", {"query": "x"})
        )
    )

    assert lookup.ran_with == []
    assert evaluator.calls == []
    assert "missing_identity" in _tool_message(state).content
    assert _only_record(auditor).decision.reason_code == "missing_identity"


def test_callable_caller_receives_the_runtime(run: Run):
    lookup = Lookup()
    runtimes: list[Any] = []

    def source(runtime: Any) -> CallerContext:
        runtimes.append(runtime)
        return HUMAN

    middleware = _middleware(RecordingEvaluator({"lookup": ALLOW}), InMemoryAuditor(), source)
    run(_agent(lookup.tool, middleware, _call("lookup", {"query": "x"})))

    (runtime,) = runtimes
    assert runtime.tool_call_id == "call-1"
    assert len(lookup.ran_with) == 1


def test_async_path_evaluates_off_the_event_loop():
    threads: list[threading.Thread] = []

    class ThreadEvaluator:
        def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
            threads.append(threading.current_thread())
            return ALLOW

    agent = _agent(
        Lookup().tool,
        _middleware(ThreadEvaluator(), InMemoryAuditor()),
        _call("lookup", {"query": "x"}),
    )
    asyncio.run(agent.ainvoke({"messages": [("user", "go")]}))

    (thread,) = threads
    assert thread is not threading.main_thread()


def _task_tool(inner: Any, run: Run) -> BaseTool:
    """A stand-in for the Deep Agents ``task`` tool: runs ``inner`` as the subagent."""

    @tool
    def task(description: str, subagent_type: str) -> str:
        """Start a subagent."""
        run(inner)
        return f"{subagent_type} finished"

    return task


def test_task_delegates_to_the_subagent(run: Run):
    lookup, auditor = Lookup(), InMemoryAuditor()
    evaluator = RecordingEvaluator({"deepagents.task": ALLOW, "lookup": ALLOW})
    main = _middleware(evaluator, auditor)
    inner = _agent(
        lookup.tool, main.for_subagent("researcher"), _call("lookup", {"query": "x"}, "call-sub")
    )
    args = {"description": "look x up", "subagent_type": "researcher"}

    run(_agent(_task_tool(inner, run), main, _call("task", args, "call-task")))

    (_, _, parent), (_, _, child) = evaluator.calls
    assert parent.metadata["agent_name"] == "main"
    assert parent.delegation_depth == 0
    assert child.invoking_subject == "U_HUMAN"
    assert child.parent_span == "call-task"
    assert child.span_id == "call-sub"
    assert child.delegation_depth == 1
    assert child.metadata["agent_name"] == "researcher"
    assert child.metadata["subagent"] == "researcher"

    records = auditor.query(AuditFilter())
    assert [r.tool_name for r in records] == ["deepagents.task", "lookup"]
    assert records[1].parent_span == "call-task"
    assert current_delegated() is None


def test_filtered_task_delegates_to_the_subagent_that_starts(run: Run):
    seen: list[CallerContext | None] = []

    @tool
    def task(description: str, subagent_type: str) -> str:
        """Start a subagent."""
        seen.append(current_delegated())
        return subagent_type

    decision = Decision(action=Action.FILTER, redacted_args={"subagent_type": "reader"})
    middleware = _middleware(RecordingEvaluator({"deepagents.task": decision}), InMemoryAuditor())
    args = {"description": "d", "subagent_type": "writer"}

    state = run(_agent(task, middleware, _call("task", args)))

    assert _tool_message(state).content == "reader"
    (child,) = seen
    assert child is not None
    assert child.metadata["subagent"] == "reader"


def test_denied_task_never_starts_the_subagent(run: Run):
    lookup, auditor = Lookup(), InMemoryAuditor()
    evaluator = RecordingEvaluator({"lookup": ALLOW})  # deepagents.task is unmapped: deny
    main = _middleware(evaluator, auditor)
    inner = _agent(lookup.tool, main.for_subagent("researcher"), _call("lookup", {"query": "x"}))
    args = {"description": "d", "subagent_type": "researcher"}

    state = run(_agent(_task_tool(inner, run), main, _call("task", args)))

    assert _tool_message(state).status == "error"
    assert lookup.ran_with == []
    assert _only_record(auditor).tool_name == "deepagents.task"
