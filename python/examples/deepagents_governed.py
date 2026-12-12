"""A LangChain Deep Agents agent with every tool call governed by Agentware.

The main agent plans with ``write_todos``, hands a lookup to a subagent, then
tries a write that policy denies. The script prints the tool manifest the
harness would publish and one audit record per tool call, the subagent's
included.

By default nothing leaves this machine: a scripted model plays the agent's
turns. From ``python/``:

    pip install -e ".[deepagents]"
    python examples/deepagents_governed.py

To use a real model behind an OpenAI-compatible ``/v1`` endpoint, also install
``langchain-openai``. The key comes from ``OPENAI_API_KEY``, when one is needed:

    python examples/deepagents_governed.py --endpoint http://localhost:8000/v1 --model my-model

``--sync`` publishes the manifest to the control plane before the agent runs. It
reads ``KEI_RUNTIME_CONTROL_PLANE_URL`` and ``KEI_RUNTIME_TOKEN``.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from langchain.agents.middleware import TodoListMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from haikeilabs.agentware.integrations.deepagents import (
    GovernanceConfig,
    create_governed_deep_agent,
    deepagents_tool_manifest,
    sync_deepagents_tools,
)
from haikeilabs.agentware.kei.tool_sync import ToolManifestSyncConfig
from haikeilabs.agentware.middleware.audit import AuditFilter, InMemoryAuditor
from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision
from haikeilabs.agentware.toolspec import ToolSpec

TASK = "Plan your work, have the researcher look up ticket T-1, then close it."


@tool
def lookup_ticket(ticket_id: str) -> str:
    """Return a ticket's status."""
    return f"{ticket_id}: open, waiting for a reply"


@tool
def close_ticket(ticket_id: str) -> str:
    """Close a ticket."""
    return f"{ticket_id}: closed"


def _spec(name: str, description: str, operation_class: str) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        service="tickets",
        source="example",
        operation_class=operation_class,
        route={"harness_executor": {"executor": "example", "registration": name}},
    )


# Every tool that is not a Deep Agents built-in needs a spec.
TOOL_SPECS = [
    _spec("lookup_ticket", "Return a ticket's status.", "read"),
    _spec("close_ticket", "Close a ticket.", "write"),
]


class AllowList:
    """Allows the listed tools and denies everything else.

    Stands in for a real policy. A harness governed by Kei uses
    ``KeiProxyEvaluator`` here instead.
    """

    def __init__(self, *allowed: str) -> None:
        self._allowed = allowed

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        if tool_name in self._allowed:
            return Decision(action=Action.ALLOW, rule="allow-list")
        return Decision(
            action=Action.DENY, reason_code="not_allowed", hint="Tell the user you cannot do this."
        )


class ScriptedModel(GenericFakeChatModel):
    """Plays back fixed turns, so the example needs no model server."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        return self


def _call(call_id: str, name: str, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def scripted_models() -> tuple[BaseChatModel, BaseChatModel]:
    """Return the main agent's and the researcher's scripted models."""
    main = [
        _call("call-1", "write_todos", todos=[{"content": "Check T-1", "status": "in_progress"}]),
        _call("call-2", "task", description="Look up T-1", subagent_type="researcher"),
        _call("call-3", "close_ticket", ticket_id="T-1"),
        AIMessage(content="T-1 is open and waiting for a reply. I am not allowed to close it."),
    ]
    researcher = [
        _call("call-4", "lookup_ticket", ticket_id="T-1"),
        AIMessage(content="T-1 is open, waiting for a reply."),
    ]
    return ScriptedModel(messages=iter(main)), ScriptedModel(messages=iter(researcher))


def endpoint_model(endpoint: str, model: str) -> BaseChatModel:
    """Return a model served behind an OpenAI-compatible ``/v1`` endpoint."""
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise SystemExit("--endpoint needs langchain-openai: pip install langchain-openai") from exc
    return ChatOpenAI(
        base_url=endpoint, model=model, api_key=os.environ.get("OPENAI_API_KEY", "not-needed")
    )


def run(main_model: BaseChatModel, researcher_model: BaseChatModel) -> tuple[str, InMemoryAuditor]:
    """Run the governed agent; return its answer and the audit trail."""
    auditor = InMemoryAuditor()
    agent = create_governed_deep_agent(
        main_model,
        [close_ticket],
        governance=GovernanceConfig(
            # Built-ins are named deepagents.<tool> in policy and audit.
            evaluator=AllowList("deepagents.write_todos", "deepagents.task", "lookup_ticket"),
            auditor=auditor,
            # invoking_subject is the person the agent is working for.
            caller=CallerContext(invoking_subject="user@example.com", session_id="example"),
        ),
        # Deep Agents offers write_todos only when this middleware is passed.
        middleware=[TodoListMiddleware()],
        subagents=[
            {
                "name": "researcher",
                "description": "Looks up tickets.",
                "system_prompt": "Look up the ticket and report its status.",
                "model": researcher_model,
                "tools": [lookup_ticket],
            }
        ],
        tool_specs=TOOL_SPECS,
    )
    state = agent.invoke({"messages": [("user", TASK)]})
    return str(state["messages"][-1].text), auditor


def print_audit(auditor: InMemoryAuditor) -> None:
    """Print one JSON line per audited tool call."""
    for record in auditor.query(AuditFilter()):
        print(
            json.dumps(
                {
                    "tool": record.tool_name,
                    "action": record.decision.action.value,
                    "reason_code": record.decision.reason_code,
                    "invoking_subject": record.invoking_subject,
                    "delegation_depth": record.delegation_depth,
                    "parent_span": record.parent_span,
                    "args": record.args,
                }
            )
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A governed Deep Agents agent.")
    parser.add_argument("--endpoint", help="OpenAI-compatible /v1 URL (default: scripted model)")
    parser.add_argument("--model", help="model name at --endpoint")
    parser.add_argument("--sync", action="store_true", help="publish the tool manifest first")
    args = parser.parse_args(argv)
    if bool(args.endpoint) != bool(args.model):
        parser.error("--endpoint and --model go together")

    print("== Tool manifest ==")
    print(json.dumps(deepagents_tool_manifest(TOOL_SPECS), indent=2))
    if args.sync:
        # Raises ToolManifestSyncError on failure: do not serve unpublished tools.
        result = sync_deepagents_tools(TOOL_SPECS, ToolManifestSyncConfig.from_env())
        print(f"Published {result.tool_count} tools.")

    if args.endpoint:
        model = endpoint_model(args.endpoint, args.model)
        answer, auditor = run(model, model)
    else:
        answer, auditor = run(*scripted_models())

    print("\n== Audit records ==")
    print_audit(auditor)
    print("\n== Answer ==")
    print(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
