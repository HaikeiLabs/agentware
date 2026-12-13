"""Shared kei.tool-manifest/v4 loader fixture replay (fixtures/toolspec/manifest-v4).

Runs all 22 manifest-v4 cases and records them the way manifest_v3_loader_test.py
and conformance.py do.
"""

import json
from pathlib import Path

import pytest

from haikeilabs.agentware.toolspec import (
    ManifestV3Error,
    load_manifest_v4,
    parse_manifest_v4,
)
from tests.conformance import record

INDEX = Path(__file__).resolve().parents[2] / "fixtures" / "toolspec" / "manifest-v4" / "index.json"


def test_manifest_v4_loader_walks_every_fixture_case() -> None:
    """Run all valid and invalid cases from the shared v4 fixture set."""
    index = json.loads(INDEX.read_text())

    for case in index["valid"]:
        input_path = INDEX.parent / case["input"]
        raw = input_path.read_bytes()
        specs = load_manifest_v4(input_path)
        # Valid cases: parsing succeeds and preserves tool order.
        assert len(specs) == len(json.loads(raw)["tools"]), case["name"]
        for i, spec in enumerate(specs):
            assert spec.name == json.loads(raw)["tools"][i]["name"], case["name"]
        record("toolspec/manifest-v4/index.json", "valid", case["name"])

    for case in index["invalid"]:
        path = INDEX.parent / case["input"]
        with pytest.raises(ManifestV3Error):
            load_manifest_v4(path)
        record("toolspec/manifest-v4/index.json", "invalid", case["name"])


def test_parse_accepts_str_and_bytes() -> None:
    data = (INDEX.parent / "valid" / "minimal.json").read_bytes()
    assert len(parse_manifest_v4(data)) == len(parse_manifest_v4(data.decode("utf-8")))


def test_load_of_a_missing_file_raises_file_not_found() -> None:
    with pytest.raises(FileNotFoundError):
        load_manifest_v4(INDEX.parent / "valid" / "does-not-exist.json")
