"""Tests for the model-side guardrails on a real LangChain agent (DZ7).

Every behaviour runs through both ``invoke`` and ``ainvoke``: the sync and
async hooks are separate code.
"""

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest

pytest.importorskip("langchain", reason="langchain is not installed")

from langchain.agents import create_agent  # noqa: E402
from langchain.agents.structured_output import ToolStrategy  # noqa: E402
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from haikeilabs.agentware.integrations.deepagents import (  # noqa: E402
    AgentwareGuardrailsMiddleware,
    AgentwareToolMiddleware,
    GovernanceConfig,
    GuardrailConfig,
)
from haikeilabs.agentware.middleware.audit import InMemoryAuditor  # noqa: E402
from haikeilabs.agentware.middleware.inference import RetriesExhaustedError  # noqa: E402
from haikeilabs.agentware.middleware.types import CallerContext  # noqa: E402

from .fakes import RecordingEvaluator, ScriptedChatModel  # noqa: E402

HUMAN = CallerContext(user_id="agent", invoking_subject="U_HUMAN", session_id="S1")
QWEN_CALL = (
    "<tool_call>\n<function=lookup>\n<parameter=query>\nweather\n</parameter>\n"
    "</function>\n</tool_call>"
)
DONE = AIMessage(content="done")


class RecordingModel(ScriptedChatModel):
    """A scripted model that keeps the messages of every request."""

    requests: list[list[BaseMessage]] = Field(default_factory=list)

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
        self.requests.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


class Harness:
    """An agent with ``lookup`` and ``publish``, run through one path."""

    def __init__(self, use_async: bool) -> None:
        self.use_async = use_async
        self.ran: list[tuple[str, dict[str, Any]]] = []
        self.model = RecordingModel([])

        @tool
        def lookup(query: str = "") -> str:
            """Look something up."""
            self.ran.append(("lookup", {"query": query}))
            return "found"

        @tool
        def publish() -> str:
            """Publish the answer."""
            self.ran.append(("publish", {}))
            return "published"

        self.tools = [lookup, publish]

    def run(
        self,
        config: GuardrailConfig,
        turns: Sequence[AIMessage],
        *,
        caller: CallerContext = HUMAN,
        outer: Sequence[Any] = (),
        thread_id: str | None = None,
        **agent: Any,
    ) -> dict[str, Any]:
        self.model = RecordingModel(turns)
        guardrails = AgentwareGuardrailsMiddleware(config, caller)
        graph = create_agent(
            self.model, **{"tools": self.tools, "middleware": [*outer, guardrails], **agent}
        )
        inputs = {"messages": [("user", "go")]}
        run_config = {"configurable": {"thread_id": thread_id}} if thread_id else {}
        if self.use_async:
            return asyncio.run(graph.ainvoke(inputs, run_config))
        return graph.invoke(inputs, run_config)

    def nudges(self) -> list[str]:
        """The nudge each model request ended with; empty string for none."""
        return [
            str(r[-1].content) if len(r) > 1 and isinstance(r[-1], HumanMessage) else ""
            for r in self.model.requests
        ]


@pytest.fixture(params=[False, True], ids=["invoke", "ainvoke"])
def harness(request: pytest.FixtureRequest) -> Harness:
    return Harness(use_async=request.param)


def _call(name: str, call_id: str = "call-1", **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _human_texts(state: dict[str, Any]) -> list[Any]:
    return [m.content for m in state["messages"] if isinstance(m, HumanMessage)]


def test_qwen_xml_text_is_rescued_into_a_tool_call(harness: Harness):
    written = AIMessage(content=QWEN_CALL, id="msg-1", response_metadata={"model": "qwen"})

    state = harness.run(GuardrailConfig(), [written, DONE])

    assert harness.ran == [("lookup", {"query": "weather"})]
    rescued = state["messages"][1]
    (call,) = rescued.tool_calls
    assert (call["name"], call["args"]) == ("lookup", {"query": "weather"})
    assert call["id"]
    assert state["messages"][2].tool_call_id == call["id"]
    assert (rescued.id, rescued.response_metadata) == ("msg-1", {"model": "qwen"})
    assert state["messages"][-1].content == "done"
    assert harness.nudges() == ["", ""]


def test_rescue_can_be_turned_off(harness: Harness):
    config = GuardrailConfig(rescue_text_tool_calls=False)

    state = harness.run(config, [AIMessage(content=QWEN_CALL)])

    assert harness.ran == []
    assert state["messages"][-1].content == QWEN_CALL


def test_a_rescued_call_still_goes_through_policy(harness: Harness):
    auditor = InMemoryAuditor()
    governance = AgentwareToolMiddleware(
        GovernanceConfig(RecordingEvaluator({}), auditor, HUMAN)  # denies every tool
    )

    state = harness.run(GuardrailConfig(), [AIMessage(content=QWEN_CALL), DONE], outer=[governance])

    assert harness.ran == []
    (denied,) = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert "denied by policy" in denied.content


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param("The weather is fine.", id="text"),
        pytest.param('The record is {"name": {"first": "Ada"}}.', id="json-with-object-name"),
        pytest.param('{"name": "lookup", "args": ["weather"]}', id="args-not-an-object"),
        pytest.param("", id="empty"),
    ],
)
def test_a_final_answer_is_returned_unchanged_and_not_retried(harness: Harness, answer: str):
    state = harness.run(GuardrailConfig(), [AIMessage(content=answer)])

    assert len(harness.model.requests) == 1
    assert state["messages"][-1].content == answer
    assert state["messages"][-1].tool_calls == []


def test_unknown_tool_is_retried_with_a_nudge(harness: Harness):
    state = harness.run(GuardrailConfig(), [_call("search"), _call("lookup"), DONE])

    assert harness.ran == [("lookup", {"query": ""})]
    first, second, third = harness.nudges()
    assert (first, third) == ("", "")
    assert second.startswith("Tool 'search' does not exist.")
    # Neither the nudge nor the rejected call reaches the state.
    assert _human_texts(state) == ["go"]
    assert [c["name"] for m in state["messages"] for c in getattr(m, "tool_calls", [])] == [
        "lookup"
    ]


def test_unknown_tool_exhausts_the_retries(harness: Harness):
    config = GuardrailConfig(max_model_retries=2)

    with pytest.raises(RetriesExhaustedError, match="after 3 attempts"):
        harness.run(config, [_call("search")] * 5)

    assert len(harness.model.requests) == 3
    # Nudges do not pile up: each retry is the original request plus one.
    assert [len(r) for r in harness.model.requests] == [1, 2, 2]


def test_zero_retries_raises_on_the_first_invalid_step(harness: Harness):
    with pytest.raises(RetriesExhaustedError):
        harness.run(GuardrailConfig(max_model_retries=0), [_call("search")])

    assert len(harness.model.requests) == 1


def test_terminal_nudge_is_only_in_the_retry_request(harness: Harness):
    config = GuardrailConfig(steps={"publish": ["lookup"]}, terminal_tool="publish")
    turns = [
        AIMessage(content="I am finished."),
        AIMessage(content="Really finished."),
        _call("lookup", "call-1"),
        _call("publish", "call-2"),
        DONE,
    ]

    state = harness.run(config, turns)

    assert [name for name, _ in harness.ran] == ["lookup", "publish"]
    nudges = harness.nudges()
    assert nudges[0] == nudges[3] == nudges[4] == ""
    # The tier rises with each retry.
    assert nudges[1].startswith("You cannot call publish yet.")
    assert nudges[2].startswith("You must call one of these tools now: lookup.")

    assert _human_texts(state) == ["go"]
    contents = [m.content for m in state["messages"]]
    assert "I am finished." not in contents
    assert contents[-1] == "done"


def test_terminal_tool_without_missing_steps_is_asked_for_by_name(harness: Harness):
    config = GuardrailConfig(terminal_tool="publish")

    harness.run(config, [AIMessage(content="I am finished."), _call("publish"), DONE])

    assert harness.ran == [("publish", {})]
    nudge = harness.nudges()[1]
    assert "Available tools: publish." in nudge
    assert "cannot call publish" not in nudge


def test_terminal_step_exhausts_the_retries(harness: Harness):
    config = GuardrailConfig(terminal_tool="publish", max_model_retries=1)

    with pytest.raises(RetriesExhaustedError, match="after 2 attempts"):
        harness.run(config, [DONE] * 3)


def test_terminal_tool_the_agent_is_not_offered_is_not_enforced(harness: Harness):
    config = GuardrailConfig(terminal_tool="publish")

    state = harness.run(config, [DONE], tools=harness.tools[:1])

    assert state["messages"][-1].content == "done"


def test_terminal_step_uses_the_thread_id_without_a_session(harness: Harness):
    caller = CallerContext(invoking_subject="U_HUMAN")
    config = GuardrailConfig(terminal_tool="publish")
    turns = [_call("publish"), DONE]

    state = harness.run(config, turns, caller=caller, thread_id="T1")
    assert state["messages"][-1].content == "done"

    with pytest.raises(ValueError, match="guardrails need a session"):
        harness.run(config, [DONE], caller=caller)


class Report(BaseModel):
    """A structured final answer."""

    title: str


def test_structured_output_is_not_an_unknown_tool(harness: Harness):
    turns = [_call("Report", "call-1", wrong="x"), _call("Report", "call-2", title="ok")]

    state = harness.run(GuardrailConfig(), turns, response_format=ToolStrategy(Report))

    assert state["structured_response"] == Report(title="ok")
    assert harness.nudges() == ["", ""]


def test_structured_output_waits_for_the_terminal_tool(harness: Harness):
    turns = [_call("Report", title="early"), _call("publish"), _call("Report", title="ok")]

    state = harness.run(
        GuardrailConfig(terminal_tool="publish"), turns, response_format=ToolStrategy(Report)
    )

    assert harness.ran == [("publish", {})]
    assert state["structured_response"] == Report(title="ok")


def test_provider_tools_given_as_dicts_are_known(harness: Harness):
    """A tool the provider runs is offered as a dict; calling it is not an unknown tool."""
    search = {"type": "function", "function": {"name": "search", "parameters": {}}}
    config = GuardrailConfig(max_model_retries=0)

    harness.run(config, [_call("search"), DONE], tools=[*harness.tools, search])

    assert harness.nudges() == ["", ""]
