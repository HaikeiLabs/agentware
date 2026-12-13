"""Shared kei.tool-manifest/v4 loader fixture replay (fixtures/toolspec/manifest-v4).

Runs all 22 manifest-v4 cases and records them the way manifest_v3_loader_test.py
and conformance.py do.
"""

import json
from pathlib import Path
from typing import Any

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


def connector_document() -> dict[str, Any]:
    document: dict[str, Any] = json.loads(
        (INDEX.parent / "valid" / "connector-plan.json").read_text()
    )
    return document


def test_a_resource_parent_without_an_id_is_a_manifest_error() -> None:
    document = connector_document()
    del document["tools"][0]["plan"]["operations"][0]["resource"]["parent"]["id"]
    with pytest.raises(ManifestV3Error) as caught:
        parse_manifest_v4(json.dumps(document))
    assert caught.value.code == "missing_field"


def member_paths(value: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Every object-member path in ``value``, outermost first."""
    items = value.items() if isinstance(value, dict) else enumerate(value)
    paths: list[tuple[Any, ...]] = []
    for key, child in items:
        if isinstance(value, dict):
            paths.append((*prefix, key))
        if isinstance(child, (dict, list)):
            paths.extend(member_paths(child, (*prefix, key)))
    return paths


@pytest.mark.parametrize(
    "path", member_paths(connector_document()), ids=lambda p: ".".join(map(str, p))
)
def test_deleting_or_retyping_any_member_never_escapes_as_another_error(
    path: tuple[Any, ...],
) -> None:
    """Whatever is missing or mistyped, the loader answers or raises ManifestV3Error."""
    missing = object()
    for replacement in (missing, None, True, 1, "x", [], [1], {}):
        document = connector_document()
        target: Any = document
        for key in path[:-1]:
            target = target[key]
        if replacement is missing:
            del target[path[-1]]
        else:
            target[path[-1]] = replacement
        try:
            parse_manifest_v4(json.dumps(document))
        except ManifestV3Error:
            pass


@pytest.mark.parametrize("max_items", [True, False])
def test_a_boolean_max_items_is_rejected(max_items: bool) -> None:
    document = connector_document()
    document["tools"][0]["plan"]["args_schema"]["properties"]["labels"] = {
        "type": "array",
        "maxItems": max_items,
        "items": {"type": "string"},
    }
    with pytest.raises(ManifestV3Error, match="maxItems"):
        parse_manifest_v4(json.dumps(document))


def test_a_null_resource_is_rejected() -> None:
    """null is not "absent": only an omitted resource makes a literal template valid."""
    document = json.loads((INDEX.parent / "valid" / "connector-resource-less.json").read_text())
    document["tools"][0]["plan"]["operations"][0]["resource"] = None
    with pytest.raises(ManifestV3Error, match="expected object"):
        parse_manifest_v4(json.dumps(document))


def test_null_resource_types_are_rejected() -> None:
    document = json.loads((INDEX.parent / "valid" / "connector-resource-less.json").read_text())
    document["tools"][0]["resource_types"] = None
    with pytest.raises(ManifestV3Error, match="resource_types must be an array"):
        parse_manifest_v4(json.dumps(document))
