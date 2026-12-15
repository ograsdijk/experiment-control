from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "complexity_guard.py"
_SPEC = importlib.util.spec_from_file_location("complexity_guard", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

F = "src/pkg/mod.py"


class CompareTests(unittest.TestCase):
    def test_unchanged_baseline_passes(self) -> None:
        failures, notes = guard.compare({F: {"f": [15]}}, {F: {"f": [15]}}, 10)
        self.assertEqual((failures, notes), ([], []))

    def test_new_offender_fails(self) -> None:
        failures, _ = guard.compare({F: {"g": [11]}}, {}, 10)
        self.assertEqual(failures, [f"{F}: `g` is too complex (11 > 10)"])

    def test_baselined_function_that_grew_fails(self) -> None:
        failures, _ = guard.compare({F: {"f": [16]}}, {F: {"f": [15]}}, 10)
        self.assertEqual(len(failures), 1)
        self.assertIn("grew from 15 to 16", failures[0])

    def test_same_name_in_another_file_is_not_covered(self) -> None:
        failures, _ = guard.compare({"src/pkg/other.py": {"f": [15]}}, {F: {"f": [15]}}, 10)
        self.assertEqual(len(failures), 1)

    def test_simpler_or_gone_function_passes_with_notes(self) -> None:
        failures, notes = guard.compare(
            {F: {"f": [12]}}, {F: {"f": [15], "gone": [20]}}, 10
        )
        self.assertEqual(failures, [])
        self.assertEqual(len(notes), 2)

    def test_duplicate_names_pair_largest_to_largest(self) -> None:
        baseline = {F: {"_run": [48, 18]}}
        self.assertEqual(guard.compare({F: {"_run": [48, 18]}}, baseline, 10)[0], [])
        # The smaller one grew past its own entry, still below the larger one.
        failures, _ = guard.compare({F: {"_run": [48, 19]}}, baseline, 10)
        self.assertEqual(len(failures), 1)
        # A third over-limit `_run` in the file is new.
        failures, _ = guard.compare({F: {"_run": [48, 18, 11]}}, baseline, 10)
        self.assertEqual(failures, [f"{F}: `_run` is too complex (11 > 10)"])


class BaselineTests(unittest.TestCase):
    def test_committed_baseline_matches_the_code(self) -> None:
        current, limit = guard.measure()
        failures, _ = guard.compare(current, guard.load_baseline(), limit)
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
