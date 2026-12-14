"""Typed-spec and manifest-path entry points for the tool manifest sync.

They must send exactly what ``sync_tool_manifest`` sends today for the same
manifest — the existing str/Mapping callers keep their behaviour.
"""

import json
import warnings
from pathlib import Path
from typing import Any

import httpx
import pytest

from haikeilabs.agentware.kei import (
    ToolManifestSyncConfig,
    ToolManifestSyncError,
    sync_manifest_path,
    sync_tool_manifest,
    sync_tool_specs,
)
from haikeilabs.agentware.toolspec import (
    ManifestV3Error,
    ToolSpec,
    load_manifest_v4,
    serialize_tool_specs,
    serialize_tool_specs_v3,
)

TOKEN = "kei_rt_sync-secret-token-0123456789"
URL = "https://kei.example.test/"
COUNTS = {"upserted": 1, "unchanged": 0, "disabled": 0}
TOOLSPEC_FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "toolspec"
FIXTURE = TOOLSPEC_FIXTURES / "manifest-v4"


class Recorder:
    """An httpx transport that records every request and answers 200."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            200,
            json=COUNTS,
            headers={
                "X-Kei-Tool-Manifest-Schema": "kei.tool-manifest/v4",
                "X-Kei-Supported-Tool-Manifest-Schemas": "kei.tool-manifest/v3, kei.tool-manifest/v4",
            },
        )

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def config(**overrides: Any) -> ToolManifestSyncConfig:
    return ToolManifestSyncConfig(control_plane_url=URL, token=TOKEN, **overrides)


def specs() -> list[ToolSpec]:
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


def test_sync_tool_specs_sends_exactly_what_sync_tool_manifest_sends() -> None:
    rec_specs = Recorder()
    result = sync_tool_specs(specs(), config(), transport=rec_specs.transport)
    assert result.sent and result.tool_count == 1

    rec_manifest = Recorder()
    sync_tool_manifest(serialize_tool_specs(specs()), config(), transport=rec_manifest.transport)
    (spec_req,) = rec_specs.requests
    (manifest_req,) = rec_manifest.requests
    assert spec_req.content == manifest_req.content
    assert spec_req.method == manifest_req.method == "PUT"
    assert str(spec_req.url) == "https://kei.example.test/api/v1/runtime/tools"
    assert spec_req.headers["Authorization"] == f"Bearer {TOKEN}"


def test_sync_manifest_path_sends_the_marshalled_loaded_specs() -> None:
    path = FIXTURE / "valid" / "minimal.json"
    rec = Recorder()
    result = sync_manifest_path(path, config(), transport=rec.transport)
    assert result.sent and result.tool_count == 1
    expected = serialize_tool_specs(load_manifest_v4(path))
    assert json.loads(rec.requests[0].content) == expected


def test_sync_manifest_path_sends_a_connector_tools_plan() -> None:
    path = FIXTURE / "valid" / "connector-plan.json"
    rec = Recorder()
    sync_manifest_path(path, config(), transport=rec.transport)
    (sent,) = json.loads(rec.requests[0].content)["tools"]
    assert sent["plan"] == json.loads(path.read_text())["tools"][0]["plan"]


def test_sync_manifest_path_rejects_a_v3_document() -> None:
    rec = Recorder()
    with pytest.raises(ManifestV3Error) as caught:
        sync_manifest_path(
            TOOLSPEC_FIXTURES / "manifest-v3" / "valid" / "minimal.json",
            config(),
            transport=rec.transport,
        )
    assert caught.value.code == "unsupported_schema"
    assert rec.requests == []


@pytest.mark.parametrize(
    ("fixture", "sync_mode"),
    [
        ("sync-mode-merge.json", "merge"),
        ("sync-mode-replace.json", "replace"),
        ("sync-mode-absent.json", "replace"),
    ],
)
def test_sync_manifest_path_sends_the_files_own_sync_mode(fixture: str, sync_mode: str) -> None:
    rec = Recorder()
    sync_manifest_path(FIXTURE / "valid" / fixture, config(), transport=rec.transport)
    assert json.loads(rec.requests[0].content)["sync_mode"] == sync_mode


def test_sync_manifest_path_rejects_a_null_sync_mode(tmp_path: Path) -> None:
    """null is not "absent": reading it as replace could delete catalog tools."""
    document = json.loads((FIXTURE / "valid" / "minimal.json").read_text())
    document["sync_mode"] = None
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(document))
    rec = Recorder()
    with pytest.raises(ManifestV3Error, match="sync_mode must be replace or merge"):
        sync_manifest_path(path, config(), transport=rec.transport)
    assert rec.requests == []


@pytest.mark.parametrize(("kwargs", "sent"), [({}, "replace"), ({"sync_mode": "merge"}, "merge")])
def test_sync_tool_specs_sends_the_sync_mode(kwargs: dict[str, Any], sent: str) -> None:
    rec = Recorder()
    sync_tool_specs(specs(), config(), transport=rec.transport, **kwargs)
    assert json.loads(rec.requests[0].content)["sync_mode"] == sent


@pytest.mark.parametrize("schema", ["v3", "v4"])
def test_sync_tool_specs_rejects_a_bad_sync_mode(schema: Any) -> None:
    rec = Recorder()
    with pytest.raises(ValueError, match="sync_mode must be replace or merge"):
        sync_tool_specs(
            specs(), config(), schema=schema, sync_mode="upsert", transport=rec.transport
        )
    assert rec.requests == []


def test_sync_tool_specs_with_schema_v3_sends_a_v3_document() -> None:
    rec = Recorder()
    sync_tool_specs(specs(), config(), schema="v3", transport=rec.transport)
    assert json.loads(rec.requests[0].content) == serialize_tool_specs_v3(specs())


def test_sync_tool_specs_does_not_emit_deprecation_warnings_from_the_sdk_itself() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        sync_tool_specs(specs(), config(), schema="v3", transport=Recorder().transport)
        sync_tool_specs(specs(), config(), transport=Recorder().transport)


def test_sync_tool_specs_refuses_merge_on_v3() -> None:
    """v3 always replaces, so a merge request must not be sent as one."""
    rec = Recorder()
    with pytest.raises(ValueError, match="merge requires schema v4"):
        sync_tool_specs(specs(), config(), schema="v3", sync_mode="merge", transport=rec.transport)
    assert rec.requests == []


def test_sync_tool_specs_with_no_tools_is_never_sent_when_tools_are_expected() -> None:
    rec = Recorder()
    with pytest.raises(ToolManifestSyncError, match="empty manifest"):
        sync_tool_specs([], config(), transport=rec.transport)
    assert rec.requests == []


def test_sync_tool_specs_skips_an_empty_manifest_when_no_tools_are_expected() -> None:
    rec = Recorder()
    result = sync_tool_specs([], config(expect_tools=False), transport=rec.transport)
    assert (result.sent, result.tool_count) == (False, 0)
    assert rec.requests == []
