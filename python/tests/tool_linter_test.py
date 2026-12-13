import json
import os
from pathlib import Path
from typing import Any

import pytest

from haikeilabs.agentware.lint_tools import lint_manifest
from haikeilabs.agentware.toolspec import ManifestV3Error, parse_manifest_v4


def test_shared_v4_fixture_is_valid_and_deterministic():
    path = os.path.join(
        os.path.dirname(__file__), "..", "..", "fixtures", "kei", "tool-manifest.v4.json"
    )
    raw = open(path, encoding="utf-8").read()
    assert lint_manifest(raw) == []


def test_linter_rejects_undeclared_capability_and_approval_fields():
    manifest = {
        "schema": "kei.tool-manifest/v4",
        "sync_mode": "replace",
        "tools": [
            {
                "name": "bad",
                "source": "github",
                "required_capabilities": ["admin.raw_sql"],
                "resource_types": [{"type": "repo:org/*"}],
                "operation_class": "read",
                "allow": True,
                "route": {"connector_binding": {"agent_id": "agent", "connector_id": "binding"}},
            }
        ],
    }
    errors = lint_manifest(json.dumps(manifest, indent=2))
    assert any("capability" in error for error in errors)
    assert any("resource type" in error for error in errors)
    assert any("allow" in error for error in errors)


def test_linter_rejects_unsupported_schema():
    assert lint_manifest('{"schema":"unsupported","tools":[]}') == [
        "schema must be kei.tool-manifest/v4"
    ]


def test_linter_reports_a_connector_tool_without_a_plan():
    path = os.path.join(
        os.path.dirname(__file__),
        *("..", "..", "fixtures", "toolspec", "manifest-v4", "valid", "connector-plan.json"),
    )
    manifest = json.load(open(path, encoding="utf-8"))
    assert lint_manifest(json.dumps(manifest)) == []
    del manifest["tools"][0]["plan"]
    (error,) = lint_manifest(json.dumps(manifest))
    assert error.startswith("tools[0]") and "plan is required" in error


FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "toolspec" / "manifest-v4"
INVALID = json.loads((FIXTURES / "index.json").read_text())["invalid"]


def harness_document() -> dict[str, Any]:
    return {
        "schema": "kei.tool-manifest/v4",
        "sync_mode": "replace",
        "tools": [
            {
                "name": "reddit.search",
                "service": "reddit",
                "source": "example_bot",
                "operation_class": "read",
                "description": "Search a subreddit.",
                "route": {"harness_executor": {"executor": "bot", "registration": "reddit.search"}},
            }
        ],
    }


@pytest.mark.parametrize("case", INVALID, ids=lambda case: case["name"])
def test_linter_rejects_every_manifest_the_loader_rejects(case: dict[str, Any]) -> None:
    assert lint_manifest((FIXTURES / case["input"]).read_text()) != []


DELETE = object()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("description", DELETE),
        ("description", None),
        ("description", "x" * 1025),
        ("source", "example-bot"),
        ("source", "Example"),
        ("source", "x" * 65),
        ("service", DELETE),
        ("service", "two words"),
        ("service", "x" * 65),
        ("name", DELETE),
        ("name", 5),
        ("name", "Reddit.Search"),
        ("name", "x" * 129),
        ("enabled", "yes"),
        ("parameters", {}),
        ("operation_class", "admin"),
    ],
)
def test_linter_applies_the_loader_rules_to_each_tool(field: str, value: object) -> None:
    document = harness_document()
    assert lint_manifest(json.dumps(document)) == []
    if value is DELETE:
        del document["tools"][0][field]
    else:
        document["tools"][0][field] = value
    with pytest.raises(ManifestV3Error):
        parse_manifest_v4(json.dumps(document))
    errors = lint_manifest(json.dumps(document))
    assert errors and all(error.startswith("tools[0]") for error in errors)


@pytest.mark.parametrize(
    "change",
    [{"sync_mode": "upsert"}, {"sync_mode": None}, {"extra": 1}],
    ids=["unknown sync_mode", "null sync_mode", "unknown field"],
)
def test_linter_applies_the_loader_rules_to_the_document(change: dict[str, Any]) -> None:
    assert lint_manifest(json.dumps(harness_document() | change)) != []


def test_linter_rejects_more_tools_than_the_loader_accepts() -> None:
    document = harness_document()
    (tool,) = document["tools"]
    document["tools"] = [tool | {"name": f"tool_{i:03}"} for i in range(256)]
    assert lint_manifest(json.dumps(document)) == []
    document["tools"].append(tool | {"name": "tool_256"})
    assert lint_manifest(json.dumps(document)) != []


def test_linter_reports_every_invalid_tool() -> None:
    document = harness_document()
    (tool,) = document["tools"]
    document["tools"] = [tool | {"name": 5}, tool | {"source": "example-bot"}]
    errors = lint_manifest(json.dumps(document))
    assert any(error.startswith("tools[0]") for error in errors)
    assert any(error.startswith("tools[1]") for error in errors)
