"""Tests for create_governed_deep_agent on the real Deep Agents library (DZ8)."""

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import pytest

pytest.importorskip("deepagents", reason="deepagents is not installed")

from deepagents.middleware.filesystem import FilesystemMiddleware  # noqa: E402
from deepagents.middleware.subagents import SubAgentMiddleware  # noqa: E402
from deepagents.profiles.harness import harness_profiles  # noqa: E402
from langchain.agents import create_agent  # noqa: E402
from langchain.agents.middleware import AgentMiddleware, TodoListMiddleware  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import StructuredTool, tool  # noqa: E402

from haikeilabs.agentware.integrations.deepagents import (  # noqa: E402
    BUILTIN_TOOLS,
    AgentwareGuardrailsMiddleware,
    AgentwareToolMiddleware,
    GovernanceConfig,
    GuardrailConfig,
    UngovernedSubagentError,
    create_governed_deep_agent,
    govern_subagents,
)
from haikeilabs.agentware.middleware.audit import (  # noqa: E402
    AuditFilter,
    AuditRecord,
    InMemoryAuditor,
)
from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision  # noqa: E402
from haikeilabs.agentware.toolspec import ToolSpec  # noqa: E402

from .fakes import RecordingEvaluator, ScriptedChatModel  # noqa: E402

HUMAN = CallerContext(user_id="agent", invoking_subject="U_HUMAN", session_id="S1")
ALLOW = Decision(action=Action.ALLOW)
ALL_BUILTINS = {builtin.policy_name: ALLOW for builtin in BUILTIN_TOOLS.values()}
DONE = AIMessage(content="done")

Run = Callable[[Any], dict[str, Any]]


@pytest.fixture(params=["invoke", "ainvoke"])
def run(request: pytest.FixtureRequest) -> Run:
    inputs = {"messages": [("user", "go")]}
    if request.param == "invoke":
        return lambda agent: agent.invoke(inputs)
    return lambda agent: asyncio.run(agent.ainvoke(inputs))


@pytest.fixture
def ran() -> list[str]:
    """The queries the ``lookup`` tool body ran with."""
    return []


@pytest.fixture
def lookup(ran: list[str]) -> Any:
    @tool
    def lookup(query: str) -> str:
        """Look something up."""
        ran.append(query)
        return f"result for {query}"

    return lookup


def _spec(name: str) -> ToolSpec:
    return ToolSpec(
        name=name,
        description="A test tool.",
        service="test",
        source="test",
        operation_class="read",
        route={"harness_executor": {"executor": "test", "registration": name}},
    )


LOOKUP_SPEC = _spec("lookup")


def _governance(
    auditor: InMemoryAuditor | None = None, **decisions: Decision
) -> tuple[GovernanceConfig, InMemoryAuditor]:
    auditor = auditor or InMemoryAuditor()
    evaluator = RecordingEvaluator({**ALL_BUILTINS, "lookup": ALLOW, **decisions})
    return GovernanceConfig(evaluator, auditor, HUMAN), auditor


def _call(name: str, call_id: str, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _task(subagent: str, call_id: str = "call-task") -> AIMessage:
    return _call("task", call_id, description="look x up", subagent_type=subagent)


def _researcher(*turns: AIMessage, **spec: Any) -> Any:
    return {
        "name": "researcher",
        "description": "Looks things up.",
        "system_prompt": "Look things up.",
        "model": ScriptedChatModel(turns),
        **spec,
    }


def _records(auditor: InMemoryAuditor) -> list[AuditRecord]:
    return auditor.query(AuditFilter())


def _tool_messages(state: dict[str, Any]) -> list[ToolMessage]:
    return [m for m in state["messages"] if isinstance(m, ToolMessage)]


# --- the main agent ---------------------------------------------------------


def test_built_ins_are_audited_at_depth_zero(run: Run):
    governance, auditor = _governance()
    turns = [
        _call("write_todos", "call-1", todos=[{"content": "x", "status": "pending"}]),
        _call("read_file", "call-2", file_path="/notes.md"),
        DONE,
    ]

    # Deep Agents 0.7 no longer adds write_todos by default.
    state = run(
        create_governed_deep_agent(
            ScriptedChatModel(turns), governance=governance, middleware=[TodoListMiddleware()]
        )
    )

    records = _records(auditor)
    assert [r.tool_name for r in records] == ["deepagents.write_todos", "deepagents.read_file"]
    assert [r.delegation_depth for r in records] == [0, 0]
    assert {r.invoking_subject for r in records} == {"U_HUMAN"}
    assert state["todos"] == [{"content": "x", "status": "pending"}]


def test_a_denied_built_in_does_not_run(run: Run):
    denied = {"deepagents.write_file": Decision(action=Action.DENY, reason_code="policy_deny")}
    governance, _ = _governance(**denied)
    turns = [_call("write_file", "call-1", file_path="/a.md", content="x"), DONE]

    state = run(create_governed_deep_agent(ScriptedChatModel(turns), governance=governance))

    (message,) = _tool_messages(state)
    assert message.status == "error"
    assert "policy_deny" in message.content
    assert not state.get("files")


# --- subagents --------------------------------------------------------------


@pytest.mark.parametrize("subagent", ["researcher", "general-purpose"])
@pytest.mark.parametrize("own_tools", [True, False], ids=["own-tools", "inherited-tools"])
def test_subagent_calls_are_audited_at_depth_one(
    run: Run, lookup: Any, ran: list[str], subagent: str, own_tools: bool
):
    governance, auditor = _governance()
    # general-purpose shares the main model, so its turns sit inside that script.
    sub_turns = [_call("lookup", "call-sub", query="x"), AIMessage(content="found x")]
    shared = subagent == "general-purpose"
    main_turns = [_task(subagent), *(sub_turns if shared else []), DONE]
    spec = _researcher(*sub_turns, **({"tools": [lookup]} if own_tools else {}))

    state = run(
        create_governed_deep_agent(
            ScriptedChatModel(main_turns),
            [lookup],
            governance=governance,
            subagents=[spec],
            tool_specs=[LOOKUP_SPEC],
        )
    )

    assert ran == ["x"]
    assert _tool_messages(state)[0].content == "found x"
    task, child = _records(auditor)
    assert (task.tool_name, task.delegation_depth) == ("deepagents.task", 0)
    assert (child.tool_name, child.delegation_depth) == ("lookup", 1)
    assert child.invoking_subject == task.invoking_subject == "U_HUMAN"
    assert child.parent_span == "call-task"
    _, _, caller = governance.evaluator.calls[1]  # type: ignore[attr-defined]
    assert caller.metadata["agent_name"] == subagent


def test_a_forked_subagent_is_governed(run: Run, lookup: Any, ran: list[str]):
    """A fork also inherits the main agent's middleware, which must not win."""
    governance, auditor = _governance()
    spec = _researcher(_call("lookup", "call-sub", query="x"), DONE, mode="fork")

    run(
        create_governed_deep_agent(
            ScriptedChatModel([_task("researcher"), DONE]),
            [lookup],
            governance=governance,
            guardrails=GuardrailConfig(),
            subagents=[spec],
            tool_specs=[LOOKUP_SPEC],
        )
    )

    assert ran == ["x"]
    assert [(r.tool_name, r.delegation_depth) for r in _records(auditor)] == [
        ("deepagents.task", 0),
        ("lookup", 1),
    ]
    _, _, caller = governance.evaluator.calls[1]  # type: ignore[attr-defined]
    assert caller.metadata["agent_name"] == "researcher"


def test_a_denied_task_never_calls_the_subagent_model(run: Run, lookup: Any):
    denied = {"deepagents.task": Decision(action=Action.DENY, reason_code="policy_deny")}
    governance, auditor = _governance(**denied)
    called: list[str] = []

    class Recording(ScriptedChatModel):
        def _generate(self, *args: Any, **kwargs: Any) -> Any:
            called.append("subagent")
            return super()._generate(*args, **kwargs)

    state = run(
        create_governed_deep_agent(
            ScriptedChatModel([_task("researcher"), DONE]),
            governance=governance,
            subagents=[_researcher(model=Recording([DONE]), tools=[lookup])],
            tool_specs=[LOOKUP_SPEC],
        )
    )

    assert called == []
    assert _tool_messages(state)[0].status == "error"
    assert [r.tool_name for r in _records(auditor)] == ["deepagents.task"]


@pytest.mark.parametrize(
    ("extra", "kind"),
    [({"runnable": object()}, "precompiled"), ({"graph_id": "g"}, "remote")],
)
def test_a_subagent_that_cannot_be_governed_is_refused(extra: dict[str, Any], kind: str):
    governance, _ = _governance()
    spec: Any = {"name": "outside", "description": "d", **extra}

    with pytest.raises(UngovernedSubagentError, match=kind):
        govern_subagents([spec], AgentwareToolMiddleware(governance))
    with pytest.raises(UngovernedSubagentError, match=kind):
        create_governed_deep_agent(ScriptedChatModel([]), governance=governance, subagents=[spec])


def test_a_compiled_subagent_is_refused_in_subagent_middleware_too():
    governance, _ = _governance()
    compiled: Any = {
        "name": "outside",
        "description": "d",
        "runnable": create_agent(ScriptedChatModel([DONE])),
    }
    sneaky = SubAgentMiddleware(backend=None, subagents=[compiled])  # type: ignore[arg-type]

    with pytest.raises(UngovernedSubagentError, match="SubAgentMiddleware"):
        create_governed_deep_agent(
            ScriptedChatModel([]), governance=governance, middleware=[sneaky]
        )
    with pytest.raises(UngovernedSubagentError, match="SubAgentMiddleware"):
        govern_subagents([_researcher(middleware=[sneaky])], AgentwareToolMiddleware(governance))


def test_govern_subagents_returns_governed_copies():
    governance, _ = _governance()
    own = TodoListMiddleware()
    spec = _researcher(middleware=[own])
    guardrails = AgentwareGuardrailsMiddleware(GuardrailConfig(), HUMAN)

    general_purpose, researcher = govern_subagents(
        [spec], AgentwareToolMiddleware(governance), guardrails
    )

    assert general_purpose["name"] == "general-purpose"
    assert [m.name for m in general_purpose["middleware"]] == [
        "AgentwareToolMiddleware",
        "AgentwareGuardrailsMiddleware",
    ]
    assert researcher["middleware"][2] is own
    assert researcher["middleware"][0]._config.agent_name == "researcher"
    assert spec["middleware"] == [own]


def test_govern_subagents_keeps_the_callers_general_purpose():
    governance, _ = _governance()
    mine: Any = {"name": "general-purpose", "description": "mine", "system_prompt": "p"}

    (spec,) = govern_subagents([mine], AgentwareToolMiddleware(governance))

    assert spec["description"] == "mine"


def test_attaching_the_middleware_twice_is_refused():
    governance, _ = _governance()
    second = AgentwareToolMiddleware(governance)

    with pytest.raises(ValueError, match="attached automatically"):
        govern_subagents([_researcher(middleware=[second])], AgentwareToolMiddleware(governance))
    with pytest.raises(ValueError, match="attached automatically"):
        create_governed_deep_agent(
            ScriptedChatModel([]), governance=governance, middleware=[second]
        )


# --- general-purpose keeps what the Deep Agents default has -----------------


def test_general_purpose_inherits_a_restricted_filesystem(run: Run):
    """Otherwise the subagent would get back the tools the caller took away."""
    governance, _ = _governance()
    turns = [
        _task("general-purpose"),
        _call("write_file", "call-sub", file_path="/a.md", content="x"),
        AIMessage(content="tried"),
        DONE,
    ]

    state = run(
        create_governed_deep_agent(
            ScriptedChatModel(turns),
            governance=governance,
            middleware=[FilesystemMiddleware(tools=["read_file"])],
        )
    )

    assert not state.get("files")


@pytest.fixture
def profile() -> Iterator[Callable[..., None]]:
    """Register a general-purpose profile for the model ``test:model``."""
    harness_profiles._get_harness_profile("test:model")  # load the built-in profiles first
    saved = dict(harness_profiles._HARNESS_PROFILES)

    def register(**edits: Any) -> None:
        harness_profiles.register_harness_profile(
            "test:model",
            harness_profiles.HarnessProfile(
                general_purpose_subagent=harness_profiles.GeneralPurposeSubagentProfile(**edits)
            ),
        )

    yield register
    harness_profiles._HARNESS_PROFILES.clear()
    harness_profiles._HARNESS_PROFILES.update(saved)


def test_general_purpose_follows_the_harness_profile(profile: Callable[..., None]):
    from haikeilabs.agentware.integrations.deepagents.agent import _general_purpose

    profile(description="Edited.", system_prompt="Edited prompt.")
    spec = _general_purpose("test:model", [], ["/skills/"])
    assert spec is not None
    assert (spec["description"], spec["system_prompt"]) == ("Edited.", "Edited prompt.")
    assert spec["skills"] == ["/skills/"]

    profile(enabled=False)
    assert _general_purpose("test:model", [], None) is None


# --- published tools --------------------------------------------------------


def _named(name: str) -> Any:
    return StructuredTool.from_function(lambda: "x", name=name, description="d")


def test_a_tool_without_a_spec_is_refused(lookup: Any):
    governance, _ = _governance()

    with pytest.raises(ValueError, match="the main agent has a tool 'lookup' with no ToolSpec"):
        create_governed_deep_agent(ScriptedChatModel([]), [lookup], governance=governance)
    with pytest.raises(ValueError, match="subagent 'researcher' has a tool 'lookup' with no"):
        create_governed_deep_agent(
            ScriptedChatModel([]), governance=governance, subagents=[_researcher(tools=[lookup])]
        )


def test_a_tool_added_by_middleware_needs_a_spec(lookup: Any):
    governance, _ = _governance()

    class Adds(AgentMiddleware):
        tools = [lookup]

    with pytest.raises(ValueError, match="no ToolSpec"):
        create_governed_deep_agent(
            ScriptedChatModel([]), governance=governance, middleware=[Adds()]
        )
    with pytest.raises(ValueError, match="no ToolSpec"):
        create_governed_deep_agent(
            ScriptedChatModel([]),
            governance=governance,
            subagents=[_researcher(middleware=[Adds()])],
        )


def test_a_plain_function_is_matched_by_its_name():
    governance, _ = _governance()

    def lookup(query: str) -> str:
        """Look something up."""
        return query

    create_governed_deep_agent(
        ScriptedChatModel([]), [lookup], governance=governance, tool_specs=[LOOKUP_SPEC]
    )


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("deepagents.lookup", "prefix belongs to the Deep Agents built-ins"),
        ("read_file", "is a Deep Agents built-in"),
    ],
)
def test_a_tool_that_could_pass_for_a_built_in_is_refused(name: str, message: str):
    governance, _ = _governance()

    with pytest.raises(ValueError, match=message):
        create_governed_deep_agent(ScriptedChatModel([]), [_named(name)], governance=governance)
    with pytest.raises(ValueError, match=message):
        create_governed_deep_agent(
            ScriptedChatModel([]),
            governance=governance,
            subagents=[_researcher(tools=[_named(name)])],
        )


def test_a_tool_the_provider_runs_is_refused():
    governance, _ = _governance()
    search = {"type": "web_search_20250305", "name": "web_search"}

    with pytest.raises(ValueError, match="provider tool"):
        create_governed_deep_agent(
            ScriptedChatModel([]), [search], governance=governance, tool_specs=[_spec("web_search")]
        )


def test_specs_that_could_not_be_published_are_refused():
    governance, _ = _governance()

    with pytest.raises(ValueError, match="duplicate"):
        create_governed_deep_agent(
            ScriptedChatModel([]), governance=governance, tool_specs=[LOOKUP_SPEC, LOOKUP_SPEC]
        )


# --- guardrails -------------------------------------------------------------


def test_terminal_tool_must_be_offered_to_the_main_agent(lookup: Any):
    governance, _ = _governance()

    def build(terminal: str, **kwargs: Any) -> Any:
        return create_governed_deep_agent(
            ScriptedChatModel([]),
            governance=governance,
            guardrails=GuardrailConfig(terminal_tool=terminal),
            tool_specs=[LOOKUP_SPEC],
            **kwargs,
        )

    build("lookup", tools=[lookup])
    build("write_file")
    with pytest.raises(ValueError, match="terminal_tool 'lokup' is not a tool"):
        build("lokup", tools=[lookup])
    # Only a subagent has it, so the main agent could never be held to it.
    with pytest.raises(ValueError, match="terminal_tool 'lookup' is not a tool"):
        build("lookup", subagents=[_researcher(tools=[lookup])])


def test_subagents_share_steps_but_not_the_terminal_tool(run: Run, lookup: Any, ran: list[str]):
    governance, _ = _governance(publish=ALLOW)
    published: list[str] = []

    @tool
    def publish() -> str:
        """Publish the answer."""
        published.append("x")
        return "published"

    # The subagent has publish too, and answers without calling it.
    researcher = _researcher(_call("lookup", "call-sub", query="x"), AIMessage(content="found x"))
    turns = [
        _task("researcher"),
        AIMessage(content="too early"),
        _call("publish", "call-publish"),
        DONE,
    ]

    state = run(
        create_governed_deep_agent(
            ScriptedChatModel(turns),
            [lookup, publish],
            governance=governance,
            guardrails=GuardrailConfig(steps={"publish": ["lookup"]}, terminal_tool="publish"),
            subagents=[researcher],
            tool_specs=[LOOKUP_SPEC, _spec("publish")],
        )
    )

    # The subagent's lookup satisfied the main agent's prerequisite.
    assert (ran, published) == (["x"], ["x"])
    assert "too early" not in [m.content for m in state["messages"]]
    assert state["messages"][-1].content == "done"
