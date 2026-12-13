"""The tests package must not shadow the installed ``deepagents`` library."""

from pathlib import Path

import pytest


def test_import_deepagents_loads_the_library():
    deepagents = pytest.importorskip("deepagents", reason="deepagents is not installed")

    tests_dir = Path(__file__).resolve().parents[1]
    assert deepagents.__file__ is not None
    assert tests_dir not in Path(deepagents.__file__).resolve().parents
