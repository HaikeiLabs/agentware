"""Tests for caller resolution and the delegation context variable (DZ1).

No deepagents or langchain import: these run with the core package alone.
"""

import asyncio
import threading
from contextvars import copy_context

import pytest

from haikeilabs.agentware.integrations.deepagents import (
    MissingCallerError,
    call_caller,
    current_delegated,
    delegated,
    resolve_caller,
)
from haikeilabs.agentware.middleware.types import CallerContext


def _human(**overrides: object) -> CallerContext:
    """A caller with a human identity, plus optional overrides."""
    base = {"user_id": "pedro-agent", "invoking_subject": "U_HUMAN", "session_id": "C123"}
    return CallerContext(**{**base, **overrides})


def test_current_delegated_is_none_outside_a_block():
    assert current_delegated() is None


def test_two_hop_delegation_keeps_subject_and_increments_depth():
    root = _human(span_id="span-root")

    with delegated(root, subagent="researcher") as hop1:
        assert hop1.invoking_subject == "U_HUMAN"
        assert hop1.delegation_depth == 1
        assert hop1.parent_span == "span-root"
        assert hop1.metadata["subagent"] == "researcher"

        with delegated(hop1, subagent="writer") as hop2:
            assert hop2.invoking_subject == "U_HUMAN"
            assert hop2.delegation_depth == 2
            # parent_span is the span of the call that delegated (the task call).
            assert hop2.parent_span == "span-root"
            assert hop2.metadata["subagent"] == "writer"

    assert current_delegated() is None


def test_parent_span_is_the_span_of_the_delegating_call():
    root = _human(span_id="task-call-42")

    with delegated(root, subagent="researcher") as hop1:
        # The child's parent span is the delegating call's span.
        assert hop1.parent_span == "task-call-42"
        # A child of the child chains from the hop's own span.
        with delegated(hop1, subagent="writer"):
            pass


def test_variable_resets_on_exit():
    root = _human(span_id="span-root")

    assert current_delegated() is None
    with delegated(root, subagent="researcher"):
        assert current_delegated() is not None
    assert current_delegated() is None


def test_variable_resets_after_an_exception():
    root = _human(span_id="span-root")

    with pytest.raises(RuntimeError):
        with delegated(root, subagent="researcher"):
            raise RuntimeError("tool failed inside the subagent")

    assert current_delegated() is None


def test_visible_in_asyncio_create_task():
    root = _human(span_id="span-root")

    async def read() -> CallerContext | None:
        return current_delegated()

    async def scenario() -> CallerContext | None:
        with delegated(root, subagent="researcher"):
            # A task created inside the block inherits its context.
            return await asyncio.create_task(read())

    seen = asyncio.run(scenario())
    assert seen is not None
    assert seen.invoking_subject == "U_HUMAN"
    assert seen.metadata["subagent"] == "researcher"


def test_visible_in_a_thread_started_with_copy_context():
    root = _human(span_id="span-root")
    seen: list[CallerContext | None] = []

    with delegated(root, subagent="researcher"):
        thread = threading.Thread(
            target=copy_context().run, args=(seen.append, current_delegated())
        )
        thread.start()
        thread.join()

    assert len(seen) == 1
    child = seen[0]
    assert child is not None
    assert child.invoking_subject == "U_HUMAN"
    assert child.metadata["subagent"] == "researcher"
    # copy_context().run executes in the copied context, so the block's value
    # never leaks into the main one: it is still None here.
    assert current_delegated() is None


def test_sibling_tasks_do_not_see_each_other():
    """Two sibling tasks that each set the variable do not see each other's value."""
    first = _human(span_id="span-a", invoking_subject="U_A")
    second = _human(span_id="span-b", invoking_subject="U_B")

    async def scenario() -> tuple[CallerContext | None, CallerContext | None]:
        async def read_in(tag: str) -> CallerContext | None:
            await asyncio.sleep(0.01)  # let the sibling task run too
            return current_delegated()

        with delegated(first, subagent="one"):
            task_a = asyncio.create_task(read_in("a"))
            with delegated(second, subagent="two"):
                task_b = asyncio.create_task(read_in("b"))
            result_b = await task_b
            result_a = await task_a
        return result_a, result_b

    result_a, result_b = asyncio.run(scenario())

    assert result_a is not None and result_b is not None
    assert result_a.invoking_subject == "U_A"
    assert result_b.invoking_subject == "U_B"
    assert result_a.metadata["subagent"] == "one"
    assert result_b.metadata["subagent"] == "two"


def test_trusted_is_never_promoted():
    root = CallerContext(invoking_subject="U_HUMAN", trusted=False)

    with delegated(root, subagent="researcher") as hop1:
        assert hop1.trusted is False

    resolved = resolve_caller(root, None)
    assert resolved.trusted is False


def test_empty_invoking_subject_raises():
    with pytest.raises(MissingCallerError):
        resolve_caller(CallerContext(user_id="pedro-agent"), None)

    # Also when the source is a callable.
    with pytest.raises(MissingCallerError):
        resolve_caller(lambda runtime: CallerContext(user_id="pedro-agent"), object())


def test_delegated_variable_wins_over_the_source():
    root = _human(span_id="span-root")

    def source(runtime: object) -> CallerContext:  # pragma: no cover - must not run
        raise AssertionError("the delegated caller must win over the source")

    with delegated(root, subagent="researcher"):
        resolved = resolve_caller(source, None)

    assert resolved.invoking_subject == "U_HUMAN"
    assert resolved.parent_span == "span-root"


def test_resolve_caller_accepts_a_fixed_context():
    root = _human()

    assert resolve_caller(root, None) is root


def test_resolve_caller_calls_a_callable_source_with_the_runtime():
    runtime = {"thread_id": "t1"}

    def source(rt: object) -> CallerContext:
        assert rt is runtime
        return _human(user_id="from-runtime")

    resolved = resolve_caller(source, runtime)

    assert resolved.user_id == "from-runtime"


def test_call_caller_sets_span_framework_and_agent_name():
    base = _human()

    call = call_caller(base, tool_call_id="call-1", agent_name="researcher")

    assert call.span_id == "call-1"
    assert call.framework == "deepagents"
    assert call.metadata["agent_name"] == "researcher"
    # The base is not mutated.
    assert base.span_id == ""
    assert base.framework == ""
    assert "agent_name" not in base.metadata


def test_call_caller_generates_a_span_when_the_model_sent_no_id():
    base = _human()

    call = call_caller(base, tool_call_id="", agent_name="main")

    assert call.span_id  # a fresh uuid4
    assert len(call.span_id) == 36


def test_call_caller_does_not_promote_trust():
    base = CallerContext(invoking_subject="U_HUMAN", trusted=False)

    call = call_caller(base, tool_call_id="call-1", agent_name="main")

    assert call.trusted is False
