"""Tests for examples/deepagents_governed.py, offline only (DZ9)."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("deepagents", reason="deepagents is not installed")

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "deepagents_governed.py"


@pytest.fixture
def example(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("deepagents_governed", EXAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def no_sync(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the manifest must not be synced")

    monkeypatch.setattr(module, "sync_deepagents_tools", no_sync)
    return module


def _sections(output: str) -> dict[str, str]:
    parts = output.split("== ")[1:]
    return {title: body.strip() for title, body in (part.split(" ==\n", 1) for part in parts)}


def test_offline_run_prints_the_manifest_and_audit_records(
    example: ModuleType, capsys: pytest.CaptureFixture[str]
):
    assert example.main([]) == 0

    sections = _sections(capsys.readouterr().out)
    manifest = json.loads(sections["Tool manifest"])
    assert manifest["schema"] == "kei.tool-manifest/v4"
    names = [entry["name"] for entry in manifest["tools"]]
    assert "deepagents.write_todos" in names
    assert names[-2:] == ["lookup_ticket", "close_ticket"]

    records = [json.loads(line) for line in sections["Audit records"].splitlines()]
    assert [(r["tool"], r["action"], r["delegation_depth"]) for r in records] == [
        ("deepagents.write_todos", "allow", 0),
        ("deepagents.task", "allow", 0),
        ("lookup_ticket", "allow", 1),
        ("close_ticket", "deny", 0),
    ]
    assert {r["invoking_subject"] for r in records} == {"user@example.com"}
    assert records[2]["parent_span"] == "call-2"


def test_sync_publishes_the_manifest_before_the_agent_runs(
    example: ModuleType, monkeypatch: pytest.MonkeyPatch
):
    order: list[Any] = []
    config = object()
    monkeypatch.setattr(example, "ToolManifestSyncConfig", SimpleNamespace(from_env=lambda: config))

    def sync(specs: Any, given: Any) -> Any:
        order.append(("sync", specs, given))
        return SimpleNamespace(tool_count=12)

    def run(*models: Any) -> Any:
        order.append("run")
        return "answer", example.InMemoryAuditor()

    monkeypatch.setattr(example, "sync_deepagents_tools", sync)
    monkeypatch.setattr(example, "run", run)

    assert example.main(["--sync"]) == 0
    assert order == [("sync", example.TOOL_SPECS, config), "run"]


def test_endpoint_needs_a_model_name(example: ModuleType):
    with pytest.raises(SystemExit):
        example.main(["--endpoint", "http://localhost:1/v1"])
