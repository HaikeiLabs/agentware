"""v4 tool-manifest sync: media type, sync_mode checks, and the v4 acknowledgment.

A v4 PUT counts only when the control plane acknowledges v4 through the
``X-Kei-Tool-Manifest-Schema`` / ``X-Kei-Supported-Tool-Manifest-Schemas``
response headers; otherwise the sync fails without retry and never falls
back to v3. The v3 path is unchanged, byte for byte.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from haikeilabs.agentware.kei import (
    TOOL_MANIFEST_V3_MEDIA_TYPE,
    TOOL_MANIFEST_V4_MEDIA_TYPE,
    ToolManifestSyncConfig,
    ToolManifestSyncError,
    sync_tool_manifest,
    sync_tool_specs,
)
from haikeilabs.agentware.toolspec import (
    MANIFEST_SCHEMA_V4,
    ToolSpec,
    parse_manifest_v3,
    serialize_tool_specs,
    serialize_tool_specs_v4,
)

TOKEN = "kei_rt_sync-secret-token-0123456789"
URL = "https://kei.example.test/"
COUNTS = {"upserted": 2, "unchanged": 0, "disabled": 0}
FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "kei" / "tool-manifest-v4-deepagents.json"
)

V3_MANIFEST = {
    "schema": "kei.tool-manifest/v3",
    "tools": [{"name": "github.get_issue"}, {"name": "github.create_issue"}],
}
V4_MANIFEST = {
    "schema": MANIFEST_SCHEMA_V4,
    "sync_mode": "merge",
    "tools": [
        {"name": "deepagents.read_file"},
        {"name": "deepagents.write_file"},
    ],
}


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


def acked(schema: str = MANIFEST_SCHEMA_V4, supported: str | None = None) -> httpx.Response:
    """A 200 that acknowledges ``schema`` (default v4), like the control plane."""
    headers = {"X-Kei-Tool-Manifest-Schema": schema}
    if supported is not None:
        headers["X-Kei-Supported-Tool-Manifest-Schemas"] = supported
    return httpx.Response(200, json=COUNTS, headers=headers)


def v4_ok() -> httpx.Response:
    return acked(
        MANIFEST_SCHEMA_V4, "kei.tool-manifest/v2, kei.tool-manifest/v3, kei.tool-manifest/v4"
    )


# --- media type selection --------------------------------------------------


def test_a_v4_put_carries_the_v4_media_type_and_the_document_unchanged() -> None:
    rec = Recorder(v4_ok())
    result = sync_tool_manifest(json.dumps(V4_MANIFEST), config(), transport=rec.transport)
    assert (result.sent, result.tool_count, result.counts) == (True, 2, COUNTS)
    (req,) = rec.requests
    assert req.method == "PUT"
    assert str(req.url) == "https://kei.example.test/api/v1/runtime/tools"
    assert req.headers["Authorization"] == f"Bearer {TOKEN}"
    assert req.headers["Content-Type"] == TOOL_MANIFEST_V4_MEDIA_TYPE
    assert req.headers["Accept"] == TOOL_MANIFEST_V4_MEDIA_TYPE
    assert json.loads(req.content) == V4_MANIFEST


def test_the_v3_path_is_unchanged_byte_for_byte() -> None:
    rec = Recorder(acked("kei.tool-manifest/v3", "kei.tool-manifest/v2, kei.tool-manifest/v3"))
    result = sync_tool_manifest(json.dumps(V3_MANIFEST), config(), transport=rec.transport)
    assert result.sent and result.tool_count == 2
    (req,) = rec.requests
    assert req.headers["Content-Type"] == TOOL_MANIFEST_V3_MEDIA_TYPE
    assert req.headers["Accept"] == TOOL_MANIFEST_V3_MEDIA_TYPE
    assert json.loads(req.content) == V3_MANIFEST


def test_merge_is_sent_as_given() -> None:
    rec = Recorder(v4_ok())
    sync_tool_manifest(V4_MANIFEST, config(), transport=rec.transport)
    assert json.loads(rec.requests[0].content)["sync_mode"] == "merge"


def test_replace_sync_mode_is_accepted() -> None:
    document = dict(V4_MANIFEST, sync_mode="replace")
    rec = Recorder(v4_ok())
    assert sync_tool_manifest(document, config(), transport=rec.transport).sent
    assert json.loads(rec.requests[0].content)["sync_mode"] == "replace"


def test_a_v4_document_without_sync_mode_is_sent_as_replace_semantics() -> None:
    document = {"schema": MANIFEST_SCHEMA_V4, "tools": V4_MANIFEST["tools"]}
    rec = Recorder(v4_ok())
    assert sync_tool_manifest(document, config(), transport=rec.transport).sent
    assert json.loads(rec.requests[0].content) == document


def test_the_deepagents_v4_fixture_syncs_unchanged() -> None:
    document = json.loads(FIXTURE.read_text())
    rec = Recorder(v4_ok())
    result = sync_tool_manifest(document, config(), transport=rec.transport)
    assert (result.sent, result.tool_count) == (True, 18)
    assert json.loads(rec.requests[0].content) == document


# --- pre-send validation ---------------------------------------------------


@pytest.mark.parametrize("schema", ["kei.tool-manifest/v2", "kei.tool-manifest/v5", "v3", "", None])
def test_an_unknown_schema_raises_before_any_request(schema: Any) -> None:
    document = {"schema": schema, "tools": V4_MANIFEST["tools"]}
    rec = Recorder()
    with pytest.raises(ToolManifestSyncError, match="unsupported tool manifest schema"):
        sync_tool_manifest(document, config(), transport=rec.transport)
    assert rec.requests == []


@pytest.mark.parametrize("sync_mode", ["upsert", "Replace", "", 3, True])
def test_a_bad_v4_sync_mode_raises_before_any_request(sync_mode: Any) -> None:
    document = {"schema": MANIFEST_SCHEMA_V4, "sync_mode": sync_mode, "tools": V4_MANIFEST["tools"]}
    rec = Recorder()
    with pytest.raises(ToolManifestSyncError, match="sync_mode must be replace or merge"):
        sync_tool_manifest(document, config(), transport=rec.transport)
    assert rec.requests == []


def test_a_v3_document_carrying_sync_mode_raises_before_any_request() -> None:
    document = dict(V3_MANIFEST, sync_mode="merge")
    rec = Recorder()
    with pytest.raises(ToolManifestSyncError, match="must not carry sync_mode"):
        sync_tool_manifest(document, config(), transport=rec.transport)
    assert rec.requests == []


def test_an_empty_v4_manifest_is_refused_like_v3() -> None:
    document = {"schema": MANIFEST_SCHEMA_V4, "sync_mode": "replace", "tools": []}
    rec = Recorder()
    with pytest.raises(ToolManifestSyncError, match="empty manifest"):
        sync_tool_manifest(document, config(), transport=rec.transport)
    assert rec.requests == []
    result = sync_tool_manifest(document, config(expect_tools=False), transport=rec.transport)
    assert (result.sent, result.tool_count) == (False, 0)
    assert rec.requests == []


# --- the v4 acknowledgment -------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=COUNTS),  # no headers at all
        acked("kei.tool-manifest/v3", "kei.tool-manifest/v2, kei.tool-manifest/v3"),
        acked(MANIFEST_SCHEMA_V4),  # schema echoed but nothing supported
        acked(MANIFEST_SCHEMA_V4, "kei.tool-manifest/v2, kei.tool-manifest/v3"),  # v4 not listed
    ],
)
def test_a_v4_2xx_without_acknowledgment_raises_after_one_attempt(response: httpx.Response) -> None:
    rec = Recorder(response)
    slept: list[float] = []
    with pytest.raises(ToolManifestSyncError, match="v4 not acknowledged"):
        sync_tool_manifest(
            V4_MANIFEST, config(attempts=5), transport=rec.transport, sleep=slept.append
        )
    assert len(rec.requests) == 1  # no retry
    assert slept == []  # never falls back to v3: one attempt, then the error


def test_the_acknowledgment_error_never_leaks_the_token() -> None:
    echo = httpx.Response(200, json=COUNTS, headers={"X-Kei-Tool-Manifest-Schema": TOKEN})
    rec = Recorder(echo)
    with pytest.raises(ToolManifestSyncError) as exc:
        sync_tool_manifest(V4_MANIFEST, config(), transport=rec.transport)
    assert TOKEN not in str(exc.value)


def test_a_v3_2xx_needs_no_acknowledgment_headers() -> None:
    rec = Recorder(httpx.Response(200, json=COUNTS))
    result = sync_tool_manifest(V3_MANIFEST, config(), transport=rec.transport)
    assert result.sent and len(rec.requests) == 1


def test_a_v4_network_failure_is_still_retried() -> None:
    rec = Recorder(httpx.ConnectError("refused"), v4_ok())
    slept: list[float] = []
    result = sync_tool_manifest(V4_MANIFEST, config(), transport=rec.transport, sleep=slept.append)
    assert result.sent and len(rec.requests) == 2
    assert slept == [1.0]


# --- serialize_tool_specs_v4 and sync_tool_specs(schema=...) --------------


def v4_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="local.echo",
            description="Echo text back",
            service="codex",
            source="codex",
            operation_class="write",
            route={"harness_executor": {"executor": "codex", "registration": "local.echo"}},
        )
    ]


def test_serialize_tool_specs_v4_round_trips_through_the_v3_loader() -> None:
    document = serialize_tool_specs_v4(v4_specs())
    assert document["schema"] == MANIFEST_SCHEMA_V4
    assert document["sync_mode"] == "replace"
    # The v4 entry shape is the v3 one: swap the document schema and the
    # strict v3 loader validates every entry.
    reloaded = json.loads(json.dumps(document))
    reloaded["schema"] = "kei.tool-manifest/v3"
    del reloaded["sync_mode"]
    specs = parse_manifest_v3(json.dumps(reloaded))
    assert [spec.to_wire() for spec in specs] == document["tools"]


def test_serialize_tool_specs_v4_defaults_to_replace_and_takes_merge() -> None:
    assert serialize_tool_specs_v4(v4_specs())["sync_mode"] == "replace"
    assert serialize_tool_specs_v4(v4_specs(), sync_mode="merge")["sync_mode"] == "merge"


@pytest.mark.parametrize("sync_mode", ["upsert", "", None])
def test_serialize_tool_specs_v4_rejects_a_bad_sync_mode(sync_mode: Any) -> None:
    with pytest.raises(ValueError, match="sync_mode must be replace or merge"):
        serialize_tool_specs_v4(v4_specs(), sync_mode=sync_mode)


def test_serialize_tool_specs_v4_validates_the_specs_like_v3() -> None:
    spec = ToolSpec(name="local.echo", description="Echo")  # no routing metadata
    with pytest.raises(ValueError, match="service is required"):
        serialize_tool_specs_v4([spec])


def test_sync_tool_specs_defaults_to_v4() -> None:
    """sync_tool_specs now defaults to v4."""
    rec_default = Recorder(v4_ok())
    result = sync_tool_specs(v4_specs(), config(), transport=rec_default.transport)
    assert result.sent
    (req,) = rec_default.requests
    assert req.headers["Content-Type"] == TOOL_MANIFEST_V4_MEDIA_TYPE
    assert json.loads(req.content) == serialize_tool_specs(v4_specs())


def test_sync_tool_specs_with_schema_v4_sends_the_v4_document() -> None:
    rec = Recorder(v4_ok())
    result = sync_tool_specs(v4_specs(), config(), schema="v4", transport=rec.transport)
    assert result.sent and result.tool_count == 1
    (req,) = rec.requests
    assert req.headers["Content-Type"] == TOOL_MANIFEST_V4_MEDIA_TYPE
    document = json.loads(req.content)
    assert document["schema"] == MANIFEST_SCHEMA_V4
    assert document["sync_mode"] == "replace"
    assert document["tools"] == serialize_tool_specs(v4_specs())["tools"]


def test_sync_tool_specs_v4_unacknowledged_raises_after_one_attempt() -> None:
    rec = Recorder(httpx.Response(200, json=COUNTS))
    with pytest.raises(ToolManifestSyncError, match="v4 not acknowledged"):
        sync_tool_specs(v4_specs(), config(attempts=5), schema="v4", transport=rec.transport)
    assert len(rec.requests) == 1
