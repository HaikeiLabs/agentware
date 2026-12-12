"""Tests for the Deep Agents v4 manifest export and sync (DZ4).

No deepagents or langchain import: these run with the core package alone.
The sync tests use ``httpx.MockTransport``; no control plane is contacted.
"""

import json
from typing import Any

import httpx
import pytest

from haikeilabs.agentware.integrations.deepagents import (
    BUILTIN_TOOLS,
    MAX_MANIFEST_TOOLS,
    builtin_tool_specs,
    deepagents_tool_manifest,
    sync_deepagents_tools,
)
from haikeilabs.agentware.kei import (
    TOOL_MANIFEST_V4_MEDIA_TYPE,
    ToolManifestSyncConfig,
    ToolManifestSyncError,
)
from haikeilabs.agentware.toolspec import MANIFEST_SCHEMA_V4, ToolSpec

TOKEN = "kei_rt_manifest-secret-token-01"
URL = "https://kei.example.test/"
COUNTS = {"upserted": 12, "unchanged": 0, "disabled": 0}


def user_spec(name: str = "lookup_ticket", **overrides: Any) -> ToolSpec:
    """A well-formed user tool spec with a harness route."""
    base: dict[str, Any] = {
        "name": name,
        "description": "Look up a ticket.",
        "service": "helpdesk",
        "source": "harness",
        "operation_class": "read",
        "route": {"harness_executor": {"executor": "my-harness", "registration": name}},
    }
    return ToolSpec(**{**base, **overrides})


def v4_ok() -> httpx.Response:
    """A 200 that acknowledges v4 through both headers, like the control plane."""
    return httpx.Response(
        200,
        json=COUNTS,
        headers={
            "X-Kei-Tool-Manifest-Schema": MANIFEST_SCHEMA_V4,
            "X-Kei-Supported-Tool-Manifest-Schemas": (
                "kei.tool-manifest/v2, kei.tool-manifest/v3, kei.tool-manifest/v4"
            ),
        },
    )


class Recorder:
    """An httpx transport that answers from a script and records every request."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def config(**overrides: Any) -> ToolManifestSyncConfig:
    return ToolManifestSyncConfig(control_plane_url=URL, token=TOKEN, **overrides)


# --- builtin_tool_specs ----------------------------------------------------


def test_builtin_tool_specs_cover_every_builtin_with_route_and_class() -> None:
    specs = builtin_tool_specs()
    assert len(specs) == 10 == len(BUILTIN_TOOLS)
    for spec in specs:
        builtin = BUILTIN_TOOLS[spec.name.removeprefix("deepagents.")]
        assert spec.service == "deepagents"
        assert spec.source == "deepagents"
        assert spec.operation_class == builtin.operation_class
        assert spec.description == builtin.description
        assert spec.route == {
            "harness_executor": {"executor": "deepagents", "registration": spec.name}
        }


def test_builtin_tool_specs_names_match_the_policy_names() -> None:
    names = [spec.name for spec in builtin_tool_specs()]
    assert names == [builtin.policy_name for builtin in BUILTIN_TOOLS.values()]
    assert all(name.startswith("deepagents.") for name in names)


# --- deepagents_tool_manifest ----------------------------------------------


def test_document_is_v4_with_builtin_first_then_user_specs_unchanged() -> None:
    user = user_spec()
    document = deepagents_tool_manifest([user])
    assert document["schema"] == MANIFEST_SCHEMA_V4
    assert document["sync_mode"] == "replace"
    tools = document["tools"]
    assert len(tools) == 11
    # Built-ins first, in BUILTIN_TOOLS order.
    assert [tool["name"] for tool in tools[:10]] == list(
        builtin.policy_name for builtin in BUILTIN_TOOLS.values()
    )
    # The user spec passes through unchanged: exactly what to_wire() produces.
    assert tools[-1] == user.to_wire()


def test_every_builtin_carries_a_harness_executor_route_and_class() -> None:
    document = deepagents_tool_manifest([])
    for tool in document["tools"]:
        route = tool["route"]
        assert list(route) == ["harness_executor"]
        assert route["harness_executor"]["executor"] == "deepagents"
        assert route["harness_executor"]["registration"] == tool["name"]
        assert tool["operation_class"] in ("read", "write")
    classes = {tool["name"]: tool["operation_class"] for tool in document["tools"]}
    assert classes["deepagents.ls"] == "read"
    assert classes["deepagents.read_file"] == "read"
    assert classes["deepagents.delete"] == "write"
    assert classes["deepagents.task"] == "write"


def test_merge_sync_mode_passes_through() -> None:
    document = deepagents_tool_manifest([], sync_mode="merge")
    assert document["sync_mode"] == "merge"


def test_an_unknown_sync_mode_raises() -> None:
    with pytest.raises(ValueError):
        deepagents_tool_manifest([], sync_mode="upsert")


# --- invalid cases ---------------------------------------------------------


@pytest.mark.parametrize("name", ["Lookup_Ticket", "lookup-ticket", "lookup ticket", "", "a..b"])
def test_a_bad_name_raises(name: str) -> None:
    with pytest.raises(ValueError):
        deepagents_tool_manifest([user_spec(name)])


def test_a_user_name_with_the_builtin_prefix_raises() -> None:
    with pytest.raises(ValueError, match="deepagents."):
        deepagents_tool_manifest([user_spec("deepagents.ls")])


def test_a_duplicate_user_name_raises() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        deepagents_tool_manifest([user_spec("lookup_ticket"), user_spec("lookup_ticket")])


def test_too_many_tools_raises() -> None:
    users = [user_spec(f"tool_{i:04d}") for i in range(MAX_MANIFEST_TOOLS)]
    with pytest.raises(ValueError, match="at most"):
        deepagents_tool_manifest(users)
    # One under the cap is fine.
    document = deepagents_tool_manifest(
        [user_spec(f"tool_{i:04d}") for i in range(MAX_MANIFEST_TOOLS - 10)]
    )
    assert len(document["tools"]) == MAX_MANIFEST_TOOLS


def test_a_spec_without_a_route_raises() -> None:
    spec = ToolSpec(name="routeless", description="no route")
    with pytest.raises(ValueError):
        deepagents_tool_manifest([spec])


# --- sync_deepagents_tools -------------------------------------------------


def test_sync_sends_the_v4_document_through_an_acking_transport() -> None:
    rec = Recorder(v4_ok())
    result = sync_deepagents_tools([user_spec()], config(), transport=rec.transport)
    assert (result.sent, result.tool_count, result.counts) == (True, 11, COUNTS)
    (req,) = rec.requests
    assert req.method == "PUT"
    assert str(req.url) == "https://kei.example.test/api/v1/runtime/tools"
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    assert req.headers["Content-Type"] == TOOL_MANIFEST_V4_MEDIA_TYPE
    document = json.loads(req.content)
    assert document["schema"] == MANIFEST_SCHEMA_V4
    assert document["sync_mode"] == "replace"
    assert len(document["tools"]) == 11


def test_sync_merge_reaches_the_document() -> None:
    rec = Recorder(v4_ok())
    sync_deepagents_tools([], config(), sync_mode="merge", transport=rec.transport)
    assert json.loads(rec.requests[0].content)["sync_mode"] == "merge"


def test_sync_without_v4_acknowledgment_fails_after_one_attempt() -> None:
    rec = Recorder(httpx.Response(200, json=COUNTS))  # no ack headers
    with pytest.raises(ToolManifestSyncError, match="v4 not acknowledged"):
        sync_deepagents_tools([], config(), transport=rec.transport)
    assert len(rec.requests) == 1


def test_sync_invalid_spec_raises_before_any_request() -> None:
    rec = Recorder(v4_ok())
    with pytest.raises(ValueError):
        sync_deepagents_tools([user_spec("deepagents.ls")], config(), transport=rec.transport)
    assert rec.requests == []
