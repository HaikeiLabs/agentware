"""The eval clients grade tool-call arguments by the SDK's one repair rule."""

import json
from pathlib import Path
from typing import Any

import pytest

from haikeilabs.agentware.evals.models import ModelBackend, create_model_client

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "fixtures/llm/tool-arguments/cases.json").read_text()
)
OPENAI_WIRE = [ModelBackend.OPENAI, ModelBackend.VLLM, ModelBackend.LLAMACPP]


class _Resp:
    def __init__(self, body: dict[str, Any]) -> None:
        self._data = json.dumps(body).encode()

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.mark.parametrize("backend", OPENAI_WIRE, ids=[b.value for b in OPENAI_WIRE])
@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_eval_client_normalizes_only_the_one_repair(monkeypatch, backend, case):
    body = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "t", "arguments": case["arguments"]},
                        }
                    ],
                },
                "finish_reason": case["finish_reason"],
            }
        ]
    }
    monkeypatch.setattr(
        "haikeilabs.agentware.evals.models.urllib.request.urlopen",
        lambda req, timeout=0: _Resp(body),
    )
    client = create_model_client(backend, "fixture", base_url="http://model.invalid/v1")
    [call] = client.complete([{"role": "user", "content": "go"}]).tool_calls
    expected = case["expected"]
    if expected.get("error"):
        # Left exactly as sent, so the grader still fails it.
        assert call["arguments"] == case["arguments"]
    elif expected["repaired"]:
        assert json.loads(call["arguments"]) == expected["arguments"]
    else:
        assert call["arguments"] == case["arguments"]
