#!/usr/bin/env python3
"""Tests for the equal-coverage gate (gate.py).

Standard library only, like the gate itself:

    make conformance-test
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate  # noqa: E402

# Sections that only some fixtures carry. Every port runs them, so the gate
# must count them like the standard four.
FAMILY_SPECIFIC = (
    ("toolformat/harmony-cases.json", "render_prompt"),
    ("toolformat/harmony-cases.json", "parse_completion"),
    ("toolformat/minimax-cases.json", "m3_format_definitions"),
)


def all_ran(cases: dict[str, list[str]]) -> dict[str, set[str]]:
    every = {c for ids in cases.values() for c in ids}
    return {language: set(every) for language in gate.LANGUAGES}


class FamilySpecificSectionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cases = gate.load_cases()

    def test_gate_counts_family_specific_sections(self) -> None:
        for fixture, section in FAMILY_SPECIFIC:
            data = json.loads((gate.FIXTURES / fixture).read_text(encoding="utf-8"))
            names = [entry["name"] for entry in data[section]]
            self.assertTrue(names, f"{fixture} has no {section} cases")
            for name in names:
                self.assertIn(gate.case_id(fixture, section, name), self.cases[fixture])

    def test_gate_passes_when_every_port_runs_every_case(self) -> None:
        _, failures = gate.check(all_ran(self.cases), self.cases, [])
        self.assertEqual(failures, [])

    def test_gate_fails_when_a_port_skips_a_case_in_a_family_specific_section(self) -> None:
        for fixture, section in FAMILY_SPECIFIC:
            for language in gate.LANGUAGES:
                with self.subTest(fixture=fixture, section=section, language=language):
                    logs = all_ran(self.cases)
                    skipped = next(c for c in self.cases[fixture] if f"#{section}/" in c)
                    logs[language].discard(skipped)
                    _, failures = gate.check(logs, self.cases, [])
                    self.assertEqual(
                        failures,
                        [f"{language}: did not run {skipped} and it is not in fixtures/EXCLUSIONS.md"],
                    )

    def test_an_exclusion_row_covers_a_skipped_family_specific_case(self) -> None:
        fixture, section = FAMILY_SPECIFIC[0]
        logs = all_ran(self.cases)
        skipped = next(c for c in self.cases[fixture] if f"#{section}/" in c)
        logs["rust"].discard(skipped)
        _, failures = gate.check(logs, self.cases, [gate.Exclusion("rust", skipped, 1)])
        self.assertEqual(failures, [])


class NoUncountedSectionTest(unittest.TestCase):
    """A new section of named cases in a counted fixture must be taught to the gate."""

    def test_every_named_case_array_is_counted(self) -> None:
        for pattern, sections in gate.FAMILIES:
            for path in sorted(gate.FIXTURES.glob(pattern)):
                data = json.loads(path.read_text(encoding="utf-8"))
                for key, value in data.items():
                    named = isinstance(value, list) and value and all(
                        isinstance(entry, dict) and "name" in entry for entry in value
                    )
                    if named:
                        with self.subTest(fixture=path.name, section=key):
                            self.assertIn(key, sections, f"{path.name}: section {key} is not counted by gate.py")


if __name__ == "__main__":
    unittest.main()
