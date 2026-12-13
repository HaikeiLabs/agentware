"""Build a Deep Agents agent whose every tool call goes through Agentware.

Needs the ``deepagents`` extra; import it through the package so a missing
extra names the install command.

Deep Agents does not pass the main agent's middleware on to its subagents.
:func:`create_governed_deep_agent` attaches governance to each of them, adds
the ``general-purpose`` subagent itself so that the default one never runs
ungoverned, and refuses what it cannot govern or what was never published.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import Any, TypeAlias, cast

from deepagents import create_deep_agent
from deepagents.middleware.async_subagents import AsyncSubAgentMiddleware
from deepagents.middleware.subagents import (
    GENERAL_PURPOSE_SUBAGENT,
    SubAgent,
    SubAgentMiddleware,
)
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from langchain_core.tools import tool as to_tool
from langgraph.graph.state import CompiledStateGraph

from haikeilabs.agentware.toolspec import ToolSpec

from ._manifest import deepagents_tool_manifest
from ._policy import BUILTIN_PREFIX, BUILTIN_TOOLS
from .governance import AgentwareToolMiddleware, GovernanceConfig
from .guardrails import AgentwareGuardrailsMiddleware, GuardrailConfig

#: A tool as ``create_deep_agent`` accepts it.
ToolLike: TypeAlias = BaseTool | Callable[..., Any] | dict[str, Any]

#: Default middleware of the general-purpose subagent. Deep Agents lets the main
#: agent's middleware replace one of these by name, in the subagent too.
_GENERAL_PURPOSE_SLOTS = frozenset(
    {
        "FilesystemMiddleware",
        "SummarizationMiddleware",
        "PatchToolCallsMiddleware",
        "AnthropicPromptCachingMiddleware",
        "ModelRefusalMiddleware",
        "SkillsMiddleware",
    }
)


class UngovernedSubagentError(ValueError):
    """Raised for a subagent whose tool calls Agentware cannot intercept."""


def govern_subagents(
    subagents: Sequence[SubAgent] | None,
    tool_middleware: AgentwareToolMiddleware,
    guardrails_middleware: AgentwareGuardrailsMiddleware | None = None,
) -> list[SubAgent]:
    """Return copies of ``subagents`` with governance attached to each.

    A governed ``general-purpose`` subagent is added unless ``subagents`` has
    one, because Deep Agents would otherwise add its own, ungoverned. This
    function cannot see the model's harness profile or the main agent's other
    settings; :func:`create_governed_deep_agent` applies those.

    Guardrails state is shared with the main agent, but subagents are not held
    to ``terminal_tool``: that rule is about the main agent's final answer.

    Raises:
        UngovernedSubagentError: A spec is precompiled (``runnable``) or remote
            (``graph_id``), or its middleware starts further subagents.
        ValueError: A spec already carries the middleware this would attach.
    """
    specs = list(subagents or ())
    if not _has_general_purpose(specs):
        specs.insert(0, cast(SubAgent, dict(GENERAL_PURPOSE_SUBAGENT)))
    return _govern(specs, tool_middleware, guardrails_middleware)


def create_governed_deep_agent(
    model: str | BaseChatModel,
    tools: Sequence[ToolLike] | None = None,
    *,
    governance: GovernanceConfig,
    guardrails: GuardrailConfig | None = None,
    subagents: Sequence[SubAgent] | None = None,
    middleware: Sequence[AgentMiddleware] = (),  # type: ignore[type-arg,unused-ignore]
    tool_specs: Sequence[ToolSpec] = (),
    **deep_agent_kwargs: Any,
) -> CompiledStateGraph:  # type: ignore[type-arg,unused-ignore]
    """Create a Deep Agents agent with every tool call governed, subagents included.

    ``tool_specs`` describes every tool that is not a Deep Agents built-in, for
    the main agent and all subagents, including tools that ``middleware`` adds.
    This function does not publish them: call ``sync_deepagents_tools`` with the
    same specs before the agent serves. ``deep_agent_kwargs`` go to
    ``create_deep_agent`` unchanged.

    Middleware that runs an agent of its own is not governed here, apart from
    the Deep Agents subagent middleware, which is refused.

    Raises:
        UngovernedSubagentError: See :func:`govern_subagents`.
        ValueError: ``tool_specs`` is not a valid manifest; a tool has no spec,
            uses a built-in's name or the ``deepagents.`` prefix, or is run by
            the model provider; or ``terminal_tool`` is not a tool of the main
            agent.
    """
    deepagents_tool_manifest(tool_specs)  # raises for specs that could not be published
    published = {spec.name for spec in tool_specs}
    specs = list(subagents or ())
    _check_tools("the main agent", tools, middleware, published)
    for spec in specs:
        _check_tools(
            f"subagent '{spec['name']}'", spec.get("tools"), spec.get("middleware"), published
        )

    tool_middleware = AgentwareToolMiddleware(governance)
    guardrails_middleware = (
        AgentwareGuardrailsMiddleware(guardrails, governance.caller) if guardrails else None
    )
    attached = _attached(tool_middleware, guardrails_middleware)
    _check_middleware("the main agent", middleware, attached)

    if not _has_general_purpose(specs):
        general_purpose = _general_purpose(model, middleware, deep_agent_kwargs.get("skills"))
        if general_purpose is not None:
            specs.insert(0, general_purpose)

    agent = create_deep_agent(
        model,
        tools,
        middleware=[*attached, *middleware],
        subagents=_govern(specs, tool_middleware, guardrails_middleware),
        **deep_agent_kwargs,
    )
    _check_built(agent, published, guardrails)
    return agent


def _has_general_purpose(specs: Iterable[SubAgent]) -> bool:
    return any(spec["name"] == GENERAL_PURPOSE_SUBAGENT["name"] for spec in specs)


def _attached(
    tool_middleware: AgentwareToolMiddleware,
    guardrails_middleware: AgentwareGuardrailsMiddleware | None,
) -> list[Any]:
    """Return the middleware to put first, policy outermost."""
    if guardrails_middleware is None:
        return [tool_middleware]
    return [tool_middleware, guardrails_middleware]


def _govern(
    specs: Sequence[SubAgent],
    tool_middleware: AgentwareToolMiddleware,
    guardrails_middleware: AgentwareGuardrailsMiddleware | None,
) -> list[SubAgent]:
    """Return copies of ``specs`` with the middleware attached."""
    guardrails = guardrails_middleware.for_subagent() if guardrails_middleware else None
    governed = []
    for spec in specs:
        name = spec["name"]
        for key, kind in (("runnable", "precompiled"), ("graph_id", "remote")):
            if key in spec:
                raise UngovernedSubagentError(
                    f"subagent '{name}' is {kind}, so its tool calls cannot be governed; "
                    "use a declarative subagent"
                )
        own = list(spec.get("middleware") or ())
        attached = _attached(tool_middleware.for_subagent(name), guardrails)
        _check_middleware(f"subagent '{name}'", own, attached)
        governed.append(cast(SubAgent, {**spec, "middleware": [*attached, *own]}))
    return governed


def _check_middleware(owner: str, own: Iterable[Any], attached: Sequence[Any]) -> None:
    """Refuse middleware that would start ungoverned subagents or replace ours.

    Deep Agents merges middleware by name, so a second one with the same name
    can silently take the place of the one attached here.
    """
    names = {m.name for m in attached}
    for m in own:
        if isinstance(m, (SubAgentMiddleware, AsyncSubAgentMiddleware)):
            raise UngovernedSubagentError(
                f"{owner} has a {m.name}, whose subagents cannot be governed; "
                "pass them in 'subagents'"
            )
        if m.name in names:
            raise ValueError(f"{owner} already has a {m.name}; it is attached automatically")


def _check_tools(
    owner: str,
    tools: Iterable[ToolLike] | None,
    middleware: Iterable[Any] | None,
    published: set[str],
) -> None:
    """Refuse tools that policy would misname, never see, or not know about."""
    names = [_tool_name(owner, tool) for tool in tools or ()]
    for name in names:
        if name in BUILTIN_TOOLS:
            raise ValueError(f"{owner} has a tool named '{name}', which is a Deep Agents built-in")
    # Middleware may supply a built-in: that is how Deep Agents customises them.
    names += [
        tool.name
        for m in middleware or ()
        for tool in getattr(m, "tools", ())
        if tool.name not in BUILTIN_TOOLS
    ]
    for name in names:
        if name.startswith(BUILTIN_PREFIX):
            raise ValueError(
                f"{owner} has a tool named '{name}'; "
                f"the '{BUILTIN_PREFIX}' prefix belongs to the Deep Agents built-ins"
            )
        _require_spec(owner, name, published)


def _require_spec(owner: str, name: str, published: set[str]) -> None:
    if name not in published:
        raise ValueError(
            f"{owner} has a tool '{name}' with no ToolSpec in tool_specs; "
            "an unpublished tool cannot be given a policy"
        )


def _tool_name(owner: str, tool: ToolLike) -> str:
    if isinstance(tool, dict):
        function = tool.get("function")
        if tool.get("type") == "function" and isinstance(function, dict) and "name" in function:
            return str(function["name"])
        raise ValueError(
            f"{owner} has a provider tool ({tool.get('name') or tool.get('type')}); "
            "the model provider may run it without a tool call that policy can decide on"
        )
    if isinstance(tool, BaseTool):
        return tool.name
    return str(to_tool(tool).name)


def _general_purpose(
    model: str | BaseChatModel,
    middleware: Iterable[Any],
    skills: list[str] | None,
) -> SubAgent | None:
    """Return the spec Deep Agents would have used by default, or ``None`` if disabled.

    An explicit spec does not inherit what the default one does, so this carries
    over the harness profile's edits, ``skills``, and any replacement the caller
    made for a default middleware, such as a ``FilesystemMiddleware`` that offers
    fewer tools.
    """
    # Private, but Deep Agents has no public way to read a registered profile.
    from deepagents.profiles.harness.harness_profiles import _harness_profile_for_model

    spec = model if isinstance(model, str) else None
    edits = _harness_profile_for_model(cast(BaseChatModel, model), spec).general_purpose_subagent
    general_purpose: dict[str, Any] = {
        **GENERAL_PURPOSE_SUBAGENT,
        "middleware": [m for m in middleware if m.name in _GENERAL_PURPOSE_SLOTS],
    }
    if skills is not None:
        general_purpose["skills"] = skills
    if edits is not None:
        if edits.enabled is False:
            return None
        if edits.description is not None:
            general_purpose["description"] = edits.description
        if edits.system_prompt is not None:
            general_purpose["system_prompt"] = edits.system_prompt
    return cast(SubAgent, general_purpose)


def _check_built(agent: Any, published: set[str], guardrails: GuardrailConfig | None) -> None:
    """Check the tools the main agent really has, including any Deep Agents added."""
    offered = set(agent.nodes["tools"].bound.tools_by_name)
    for name in sorted(offered - set(BUILTIN_TOOLS)):
        _require_spec("the main agent", name, published)
    terminal = guardrails.terminal_tool if guardrails else None
    if terminal and terminal not in offered:
        raise ValueError(
            f"terminal_tool '{terminal}' is not a tool of the main agent, "
            "so it would never be enforced"
        )


__all__ = ["UngovernedSubagentError", "create_governed_deep_agent", "govern_subagents"]
