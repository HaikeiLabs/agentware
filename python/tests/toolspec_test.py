"""Shared ToolSpec contract fixture replay."""

import json
from pathlib import Path

import pytest

from haikeilabs.agentware.toolformat import (
    AnthropicFormatter,
    DeepSeekFormatter,
    GenericFormatter,
    GLMFormatter,
    OpenAIFormatter,
    QwenFormatter,
)
from haikeilabs.agentware.toolspec import (
    ToolSpec,
    load_manifest_v4,
    parse_manifest_v4,
    serialize_tool_specs,
    serialize_tool_specs_v3,
)
from tests.conformance import record

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "toolspec" / "cases.v1.json"


def test_cases_v1_replay_wire_and_json_toolformat() -> None:
    fixture = json.loads(FIXTURE.read_text())
    cases = fixture["cases"]
    comparisons = fixture.get("toolformat_compare", {})
    formatters = {
        "generic": GenericFormatter(),
        "openai": OpenAIFormatter(),
        "deepseek": DeepSeekFormatter(),
        "glm": GLMFormatter(),
        "anthropic": AnthropicFormatter(),
        "qwen": QwenFormatter(),
    }
    assert len(cases) == 4
    for case in cases:
        spec = ToolSpec.from_dict(case["spec"])
        if "expected_wire" in case:
            assert serialize_tool_specs_v3([spec])["tools"][0] == case["expected_wire"]
        if "expected_toolformat" in case:
            for flavor, expected in case["expected_toolformat"].items():
                default_comparison = (
                    "json"
                    if flavor in {"generic", "openai", "deepseek", "glm", "anthropic"}
                    else "text"
                )
                if comparisons.get(flavor, default_comparison) != "json":
                    continue
                actual = formatters[flavor].format_tool_definitions([spec])
                assert json.loads(actual) == json.loads(expected), (case["name"], flavor)
        if "expected_error" in case:
            with pytest.raises(ValueError, match=f"^{case['expected_error']}$"):
                serialize_tool_specs([spec])
        record("toolspec/cases.v1.json", "cases", case["name"])


def test_tool_spec_converts_to_legacy_definition() -> None:
    spec = ToolSpec(name="lookup", description="Lookup", parameters={"type": "object"})
    legacy = spec.to_tool_definition()
    assert legacy.name == spec.name
    assert legacy.input_schema == spec.parameters


def test_each_tool_spec_matches_its_tool_definition_for_every_flavor() -> None:
    formatters = [
        GenericFormatter(),
        OpenAIFormatter(),
        DeepSeekFormatter(),
        GLMFormatter(),
        AnthropicFormatter(),
        QwenFormatter(),
    ]
    cases = json.loads(FIXTURE.read_text())["cases"]
    for case in cases:
        spec = ToolSpec.from_dict(case["spec"])
        definition = spec.to_tool_definition()
        for formatter in formatters:
            assert formatter.format_tool_definitions([spec]) == formatter.format_tool_definitions(
                [definition]
            ), (case["name"], formatter.model_family())


@pytest.mark.parametrize(
    ("field_name", "message"),
    [
        ("service", "service is required"),
        ("source", "source is required"),
        ("operation_class", "operation_class is required"),
        ("route", "route is required"),
    ],
)
def test_serializer_requires_explicit_wire_metadata(field_name: str, message: str) -> None:
    values = {
        "name": "missing.metadata",
        "service": "sample",
        "source": "sample",
        "operation_class": "read",
        "route": {"harness_executor": {"executor": "test", "registration": "test"}},
    }
    del values[field_name]
    spec = ToolSpec(**values)
    with pytest.raises(ValueError, match=f"^{message}$"):
        serialize_tool_specs([spec])


V4_VALID = FIXTURE.parent / "manifest-v4" / "valid"


def test_to_wire_v4_rejects_a_connector_tool_without_a_plan() -> None:
    (spec,) = load_manifest_v4(V4_VALID / "connector-plan.json")
    spec.plan = None
    with pytest.raises(ValueError, match="github.get_issue.*plan is required"):
        spec.to_wire_v4()
    assert "plan" not in spec.to_wire()  # v3 has no plan, so v3 still serializes


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("plan", {"operations": []}),
        ("required_capabilities", ["issue.read"]),
        ("resource_types", [{"type": "issue"}]),
    ],
)
def test_to_wire_v4_rejects_connector_fields_on_a_harness_route(
    field_name: str, value: object
) -> None:
    (spec,) = load_manifest_v4(V4_VALID / "minimal.json")
    setattr(spec, field_name, value)
    with pytest.raises(ValueError, match=f"harness route must not carry {field_name}"):
        spec.to_wire_v4()


@pytest.mark.parametrize("path", sorted(V4_VALID.glob("*.json")), ids=lambda path: path.stem)
def test_serialized_v4_manifests_load_again(path: Path) -> None:
    specs = load_manifest_v4(path)
    assert parse_manifest_v4(json.dumps(serialize_tool_specs(specs))) == specs
