"""Tests for Kei tool manifest export."""

import json
import os
import sys

import pytest

sys.path.insert(0, "src")

from haikeilabs.agentware.tools import BaseTool, GovernedTool, KeiScope, Result, ToolRegistry
from haikeilabs.agentware.toolspec import parse_manifest_v4


class GovernedAddTool(BaseTool):
    """Governed tool for testing manifest export."""

    @property
    def name(self) -> str:
        return "github.get_issue"

    @property
    def description(self) -> str:
        return "Fetch an issue from a GitHub repository"

    def execute(self, args: dict) -> Result:
        return Result(success=True)

    def kei_scope(self) -> KeiScope:
        return KeiScope(
            source="github",
            required_capabilities=["issue.read"],
            resource_types=[{"type": "issue", "parent_type": "repository"}],
            operation_class="read",
            service="github",
        )


class GovernedListTool(BaseTool):
    @property
    def name(self) -> str:
        return "github.list_issues"

    @property
    def description(self) -> str:
        return "List issues in a GitHub repository"

    def execute(self, args: dict) -> Result:
        return Result(success=True)

    def kei_scope(self) -> KeiScope:
        return KeiScope(
            source="github",
            required_capabilities=["issue.read"],
            resource_types=[{"type": "issue", "parent_type": "repository"}],
            operation_class="read",
            service="github",
        )


class GovernedLinearTool(BaseTool):
    @property
    def name(self) -> str:
        return "linear.get_issue"

    @property
    def description(self) -> str:
        return "Fetch an issue from Linear"

    def execute(self, args: dict) -> Result:
        return Result(success=True)

    def kei_scope(self) -> KeiScope:
        return KeiScope(
            source="linear",
            required_capabilities=["issue.read"],
            resource_types=[{"type": "issue", "parent_type": "team"}],
            operation_class="read",
            service="linear",
        )


class GovernedSlackTool(BaseTool):
    @property
    def name(self) -> str:
        return "slack.post_message"

    @property
    def description(self) -> str:
        return "Post a message to a Slack channel"

    def execute(self, args: dict) -> Result:
        return Result(success=True)

    def kei_scope(self) -> KeiScope:
        return KeiScope(
            source="github",
            required_capabilities=["issue.comment"],
            resource_types=[{"type": "issue", "parent_type": "repository"}],
            operation_class="write",
            service="slack",
        )


class GovernedEmailTool(BaseTool):
    @property
    def name(self) -> str:
        return "send_email"

    @property
    def description(self) -> str:
        return "Send an email message"

    def execute(self, args: dict) -> Result:
        return Result(success=True)

    def kei_scope(self) -> KeiScope:
        return KeiScope(
            source="github",
            required_capabilities=["issue.create"],
            resource_types=[],
            operation_class="write",
            service="email",
        )


class UngovernedEchoTool(BaseTool):
    """Tool that does NOT implement GovernedTool."""

    @property
    def name(self) -> str:
        return "local_echo"

    @property
    def description(self) -> str:
        return "Echo input back"

    def execute(self, args: dict) -> Result:
        return Result(success=True)

    # NOTE: no kei_scope() method — this tool should be excluded


class FixtureHarnessTool(BaseTool):
    @property
    def name(self) -> str:
        return "codex.shell"

    @property
    def description(self) -> str:
        return "Run a local harness action"

    def execute(self, args: dict) -> Result:
        return Result(success=True)


def fixture_path() -> str:
    return os.path.join(
        os.path.dirname(__file__), "..", "..", "fixtures", "kei", "tool-manifest.v4.json"
    )


def load_fixture() -> dict:
    with open(fixture_path()) as f:
        return json.load(f)


def issue_plan() -> dict:
    """The plan of the shared connector-plan fixture (one issue read)."""
    path = os.path.join(
        os.path.dirname(__file__),
        *("..", "..", "fixtures", "toolspec", "manifest-v4", "valid", "connector-plan.json"),
    )
    with open(path) as f:
        return json.load(f)["tools"][0]["plan"]


def test_export_matches_fixture():
    registry = ToolRegistry()
    registry.register(
        GovernedAddTool(),
        {
            "service": "github",
            "source": "github",
            "operation_class": "read",
            "route": {
                "connector_binding": {
                    "agent_id": "11111111-1111-4111-8111-111111111111",
                    "connector_id": "22222222-2222-4222-8222-222222222222",
                }
            },
            "required_capabilities": ["issue.read"],
            "resource_types": [{"type": "issue", "parent_type": "repository"}],
            "plan": issue_plan(),
        },
    )
    registry.register(
        FixtureHarnessTool(),
        {
            "service": "codex",
            "source": "codex",
            "operation_class": "write",
            "route": {"harness_executor": {"executor": "codex", "registration": "codex.shell"}},
        },
    )

    manifest_str = registry.export_kei_tool_manifest()
    manifest = json.loads(manifest_str)
    expected = load_fixture()

    assert manifest == expected, f"Manifest does not match fixture: {manifest} != {expected}"


def test_v3_connector_route_wins_over_local_dispatch_handler():
    registry = ToolRegistry()
    registry.register(
        UngovernedEchoTool(),
        {
            "service": "local",
            "source": "harness",
            "operation_class": "write",
            "route": {"harness_executor": {"executor": "pi", "registration": "local_echo"}},
        },
    )
    registry.register(
        GovernedAddTool(),
        {
            "service": "github",
            "source": "github",
            "operation_class": "read",
            "route": {"connector_binding": {"agent_id": "agent-1", "connector_id": "binding-1"}},
            "required_capabilities": ["issue.read"],
            "resource_types": [{"type": "issue", "parent_type": "repository"}],
            "plan": issue_plan(),
        },
    )
    entries = json.loads(registry.export_kei_tool_manifest())["tools"]
    assert entries[0]["name"] == "github.get_issue"
    assert isinstance(
        registry.get("github.get_issue")[0], GovernedAddTool
    )  # local execute handler remains registered
    assert entries[0]["route"] == {
        "connector_binding": {"agent_id": "agent-1", "connector_id": "binding-1"}
    }
    assert "harness_executor" not in entries[0]["route"]  # connector route wins
    assert entries[1]["route"] == {
        "harness_executor": {"executor": "pi", "registration": "local_echo"}
    }
    assert "required_capabilities" not in entries[1]
    assert "resource_types" not in entries[1]


def test_v3_connector_route_requires_agent_identity():
    registry = ToolRegistry()
    registry.register(
        GovernedAddTool(),
        {
            "service": "github",
            "source": "github",
            "operation_class": "read",
            "route": {"connector_binding": {"connector_id": "binding-1"}},
            "required_capabilities": ["issue.read"],
        },
    )
    try:
        registry.export_kei_tool_manifest()
    except ValueError as exc:
        assert "connector route" in str(exc)
    else:
        raise AssertionError("connector route without agent_id was exported")


def test_v3_export_rejects_empty_service_or_source():
    registry = ToolRegistry()
    registry.register(
        UngovernedEchoTool(),
        {
            "service": "",
            "source": "harness",
            "operation_class": "write",
            "route": {"harness_executor": {"executor": "pi", "registration": "local_echo"}},
        },
    )
    try:
        registry.export_kei_tool_manifest()
    except ValueError as exc:
        assert "service and source" in str(exc)
    else:
        raise AssertionError("invalid route registration was exported")


def test_export_empty_registry():
    registry = ToolRegistry()
    manifest_str = registry.export_kei_tool_manifest()
    manifest = json.loads(manifest_str)
    assert manifest == {"schema": "kei.tool-manifest/v4", "sync_mode": "replace", "tools": []}, (
        f"Expected empty tools, got {manifest}"
    )


def test_export_only_governed_tools():
    registry = ToolRegistry()
    registry.register(UngovernedEchoTool())
    manifest_str = registry.export_kei_tool_manifest()
    manifest = json.loads(manifest_str)
    assert manifest == {"schema": "kei.tool-manifest/v4", "sync_mode": "replace", "tools": []}, (
        "Ungoverned tools should not appear in manifest"
    )


def test_kei_scope_dataclass():
    scope = KeiScope(
        source="github", required_capabilities=["issue.create"], operation_class="write"
    )
    assert scope.source == "github"
    assert scope.operation_class == "write"
    assert scope.required_capabilities == ["issue.create"]


def test_kei_scope_default_resources():
    scope = KeiScope(source="github", required_capabilities=["issue.read"])
    assert scope.resource_types == []


def test_governed_tool_protocol_check():
    """Verify that isinstance check works at runtime."""
    tool = GovernedAddTool()
    assert isinstance(tool, GovernedTool)


def test_ungoverned_tool_protocol_check():
    """Ungoverned tools should NOT pass isinstance(GovernedTool)."""
    tool = UngovernedEchoTool()
    assert not isinstance(tool, GovernedTool)


def connector_registration(**overrides) -> dict:
    return {
        "service": "github",
        "source": "github",
        "operation_class": "read",
        "route": {"connector_binding": {"agent_id": "agent-1", "connector_id": "binding-1"}},
        "required_capabilities": ["issue.read"],
        "resource_types": [{"type": "issue", "parent_type": "repository"}],
        "plan": issue_plan(),
        **overrides,
    }


def test_export_carries_the_connector_plan():
    registry = ToolRegistry()
    registry.register(GovernedAddTool(), connector_registration())
    raw = registry.export_kei_tool_manifest()
    (spec,) = parse_manifest_v4(raw)
    assert spec.plan == issue_plan()


def test_export_rejects_a_connector_tool_without_a_plan():
    registration = connector_registration()
    del registration["plan"]
    registry = ToolRegistry()
    registry.register(GovernedAddTool(), registration)
    with pytest.raises(ValueError, match="github.get_issue.*plan is required"):
        registry.export_kei_tool_manifest()


def test_export_rejects_a_plan_on_a_harness_tool():
    registry = ToolRegistry()
    registry.register(
        FixtureHarnessTool(),
        {
            "service": "codex",
            "source": "codex",
            "operation_class": "write",
            "route": {"harness_executor": {"executor": "codex", "registration": "codex.shell"}},
            "plan": issue_plan(),
        },
    )
    with pytest.raises(ValueError, match="codex.shell.*harness route must not carry plan"):
        registry.export_kei_tool_manifest()


def test_export_rejects_the_pre_v4_operations_list():
    """v4 has no tool-level operations: they live in the plan."""
    registry = ToolRegistry()
    registry.register(GovernedAddTool(), connector_registration(operations=["github.issues.get"]))
    with pytest.raises(ValueError, match="plan"):
        registry.export_kei_tool_manifest()
