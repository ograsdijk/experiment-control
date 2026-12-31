# ruff: noqa: E402

from __future__ import annotations

import sys
import textwrap
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT / "src", ROOT / "tests"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from _temp_utils import repo_temp_dir
from experiment_control.manager import device_spec_from_yaml


def _write(base: Path, overrides: str | None) -> Path:
    (base / "driver.py").write_text("class Scope:\n    pass\n", encoding="utf-8")
    local = base / "local.yaml"
    if overrides is not None:
        local.write_text(textwrap.dedent(overrides), encoding="utf-8")
    config = base / "scope.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            # the digitizer
            device_id: scope
            local_overrides: {local.as_posix()}
            driver: {{file: {(base / "driver.py").as_posix()}, class_name: Scope}}
            init_kwargs:
              rate_hz: 100000.0  # normal
              samples: 4096
            telemetry_calls: []
            stream_calls:
              - method: read
                outputs:
                  - {{stream: waveforms, kind: frame, dtype: int16, shape: [6, 4096]}}
            """
        ),
        encoding="utf-8",
    )
    return config


class LocalOverridesTests(unittest.TestCase):
    def test_no_local_file_leaves_the_yaml_as_it_is(self) -> None:
        with repo_temp_dir("local-overrides") as base:
            config = _write(base, None)
            spec = device_spec_from_yaml(config)
            self.assertEqual(spec.device_init_kwargs["samples"], 4096)
            self.assertEqual(spec.config_yaml_text, config.read_text(encoding="utf-8"))

    def test_the_local_file_changes_values_and_the_recorded_yaml(self) -> None:
        with repo_temp_dir("local-overrides") as base:
            spec = device_spec_from_yaml(
                _write(
                    base,
                    """
                    init_kwargs: {rate_hz: 1000000.0, samples: 40960}
                    streams: {waveforms: {shape: [6, 40960], ring_slots: 100}}
                    """,
                )
            )
        self.assertEqual(
            spec.device_init_kwargs, {"rate_hz": 1000000.0, "samples": 40960}
        )
        self.assertEqual(list(spec.stream_calls[0].outputs[0].shape), [6, 40960])
        self.assertEqual(spec.stream_calls[0].outputs[0].ring_slots, 100)
        # HDF files record this text: it must show what was really used.
        recorded = yaml.safe_load(spec.config_yaml_text)
        self.assertEqual(recorded["init_kwargs"]["samples"], 40960)
        self.assertIn("# the digitizer", spec.config_yaml_text)

    def test_anything_the_yaml_does_not_have_is_an_error(self) -> None:
        cases = {
            "init_kwargs: {typo: 1}": "init_kwargs.typo",
            "streams: {other: {shape: [6, 1]}}": "streams.other",
            "streams: {waveforms: {shape: [1]}}": "number of dimensions",
            "streams: {waveforms: {shape: [6, 0]}}": "positive integers",
            "streams: {waveforms: {ring_slots: 0}}": "ring_slots",
            "streams: {waveforms: {dtype: int8}}": "unknown keys",
            "driver: {file: x.py}": "unknown keys",
            "init_kwargs: [": "local.yaml",
        }
        for text, message in cases.items():
            with self.subTest(text), repo_temp_dir("local-overrides") as base:
                config = _write(base, text)
                with self.assertRaises(TypeError) as caught:
                    device_spec_from_yaml(config)
                self.assertIn(message, str(caught.exception))
                self.assertIn("local.yaml", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
