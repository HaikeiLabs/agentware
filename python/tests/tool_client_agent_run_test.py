"""Which agent run a tool call made through ``AuditedToolClient`` belongs to."""

from typing import Any

from haikeilabs.agentware.middleware.tool_client import AuditedToolClient
from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision


class RecordingEvaluator:
    def __init__(self) -> None:
        self.callers: list[CallerContext] = []

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        self.callers.append(caller)
        return Decision(action=Action.ALLOW)


async def test_a_call_without_a_caller_claims_no_agent_run() -> None:
    # A fresh ID per call would make every tool call its own root run. With no
    # ID, the proxy records the calls under the session's run.
    evaluator = RecordingEvaluator()
    client = AuditedToolClient(evaluator=evaluator)
    for _ in range(2):
        await client.Execute("read", {}, "ada", "channel", None, lambda: "ok")
    assert [caller.agent_run_id for caller in evaluator.callers] == ["", ""]


async def test_a_call_keeps_the_callers_agent_run() -> None:
    evaluator = RecordingEvaluator()
    caller = CallerContext(invoking_subject="ada")
    client = AuditedToolClient(evaluator=evaluator)
    await client.Execute("read", {}, "ada", "channel", None, lambda: "ok", caller=caller)
    assert evaluator.callers[0].agent_run_id == caller.agent_run_id != ""
