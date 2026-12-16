"""Shared tool-argument cases: strict JSON, plus the one unclosed-object repair."""

import json
from pathlib import Path

import httpx
import pytest

from haikeilabs.agentware.llm import Message, OpenAIBackend, Role
from haikeilabs.agentware.llm.openai_backend import parse_tool_calls, repair_tool_arguments

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "fixtures/llm/tool-arguments/cases.json").read_text()
)


def _call(arguments: str) -> dict:
    return {"id": "call-1", "type": "function", "function": {"name": "t", "arguments": arguments}}


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_parse_tool_calls_fixture(case):
    raw, finish = case["arguments"], case["finish_reason"]
    expected = case["expected"]
    if expected.get("error"):
        with pytest.raises(ValueError):
            parse_tool_calls([_call(raw)], finish_reason=finish)
        assert repair_tool_arguments(raw, finish) is None
        return
    [call] = parse_tool_calls([_call(raw)], finish_reason=finish)
    assert call.arguments == expected["arguments"]
    repaired = repair_tool_arguments(raw, finish)
    assert (repaired is not None) == expected["repaired"]
    if repaired is not None:
        assert json.loads(repaired) == expected["arguments"]


def test_parse_tool_calls_defaults_to_strict():
    with pytest.raises(ValueError):
        parse_tool_calls([_call('{"issue_number": 412')])


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_backend_applies_finish_reason(case):
    response = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [_call(case["arguments"])],
                },
                "finish_reason": case["finish_reason"],
            }
        ]
    }
    backend = OpenAIBackend(
        "fixture",
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=response))
        ),
    )
    if case["expected"].get("error"):
        with pytest.raises(ValueError):
            backend.complete([Message(role=Role.USER, content="go")])
        return
    out = backend.complete([Message(role=Role.USER, content="go")])
    assert out.tool_calls[0].arguments == case["expected"]["arguments"]
