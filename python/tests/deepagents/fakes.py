"""Offline fakes for the Deep Agents integration tests.

Importing this module needs ``langchain-core``; call ``pytest.importorskip``
first.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from haikeilabs.agentware.middleware.types import Action, CallerContext, Decision


class ScriptedChatModel(GenericFakeChatModel):
    """Chat model that replays a list of ``AIMessage``s, one per turn.

    Give each agent and subagent in a test its own instance, so their turns
    never interleave in one script.
    """

    def __init__(self, messages: Sequence[AIMessage], **kwargs: Any) -> None:
        super().__init__(messages=iter(messages), **kwargs)

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        """Ignore the tools: the script already says which ones are called."""
        return self


class RecordingEvaluator:
    """Returns the decision mapped to a policy tool name; denies unmapped tools."""

    def __init__(self, decisions: Mapping[str, Decision]) -> None:
        self._decisions = dict(decisions)
        self.calls: list[tuple[str, dict[str, Any], CallerContext]] = []

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        self.calls.append((tool_name, dict(args), caller))
        unmapped = Decision(action=Action.DENY, reason_code="unmapped_tool")
        return self._decisions.get(tool_name, unmapped)


class RaisingEvaluator:
    """Raises on every call, like an unreachable policy endpoint."""

    def __init__(self, exc: Exception | None = None) -> None:
        self._exc = exc or RuntimeError("policy endpoint unreachable")

    def evaluate(self, tool_name: str, args: dict[str, Any], caller: CallerContext) -> Decision:
        raise self._exc
