# ruff: noqa: E402

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from experiment_control.processes.stream_analysis import (
    NodeSpec,
    StreamAnalysisProcess,
    _execute_trace_window_op,
    compile_workspace_graph,
)
from experiment_control.stream_axis import IDENTITY_AXIS, ResolvedStreamAxis

TRACE_S = 0.04096


def _axis(rate_hz: float) -> ResolvedStreamAxis:
    return ResolvedStreamAxis(
        units="s", label="t", increment=1 / rate_hz, origin=8e-4, source="run_metadata"
    )


UNRESOLVED = ResolvedStreamAxis(
    units=None, label=None, increment=1.0, origin=0.0, source="unresolved"
)


def _node(op: str, **params: float) -> NodeSpec:
    return NodeSpec(node_id="n", op=op, inputs={"trace": "raw"}, params=params)


def _graph(*nodes: dict) -> dict:
    raw = {
        "node_id": "raw",
        "op": "source.stream",
        "params": {"device_id": "d", "stream": "s"},
    }
    return {
        "workspace_id": "w",
        "graph": {"nodes": [raw, *nodes]},
        "publish": {"outputs": [{"output_id": "o", "node_id": nodes[-1]["node_id"]}]},
    }


class TimeWindowTests(unittest.TestCase):
    def test_seconds_match_the_indices_at_the_normal_rate(self) -> None:
        trace = np.random.default_rng(0).normal(size=4096)
        axis = _axis(100_000.0)
        for op, by_index, by_time in (
            ("trace.crop", {"start_idx": 250, "stop_idx": 4096}, {"start_s": 2.5e-3, "stop_s": TRACE_S}),
            ("trace.window_mean", {"start_idx": 3096, "stop_idx": 4096}, {"start_s": 0.03096, "stop_s": TRACE_S}),
            ("trace.subtract_background", {"bg_start_idx": 200, "bg_stop_idx": 800}, {"bg_start_s": 2e-3, "bg_stop_s": 8e-3}),
            ("trace.integrate", {}, {"sample_period_s": 1e-5}),
        ):
            with self.subTest(op):
                np.testing.assert_array_equal(
                    _execute_trace_window_op(_node(op, **by_time), trace, axis),
                    _execute_trace_window_op(_node(op, **by_index), trace, axis),
                )

    def test_results_do_not_depend_on_the_sample_rate(self) -> None:
        results = []
        for rate_hz in (100_000.0, 1_000_000.0, 50_000_000.0):
            t = np.arange(round(TRACE_S * rate_hz)) / rate_hz
            trace = 5.0 + np.exp(-(((t - 0.01) / 2e-3) ** 2))
            axis = _axis(rate_hz)
            for op, params in (
                ("trace.subtract_background", {"bg_start_s": 0.03, "bg_stop_s": TRACE_S}),
                ("trace.crop", {"start_s": 1e-4, "stop_s": 0.019}),
                ("trace.integrate", {"sample_period_s": 1e-5}),
            ):
                trace = _execute_trace_window_op(_node(op, **params), trace, axis)
            results.append(trace)
        np.testing.assert_allclose(results, results[0], rtol=1e-3)
        self.assertGreater(results[0], 100.0)

    def test_no_result_while_the_sample_period_is_unknown(self) -> None:
        trace = np.ones(100)
        for axis in (UNRESOLVED, IDENTITY_AXIS):
            self.assertIsNone(
                _execute_trace_window_op(_node("trace.crop", start_s=0.0), trace, axis)
            )
            # Windows in samples never needed it.
            self.assertEqual(
                _execute_trace_window_op(_node("trace.integrate"), trace, axis), 100.0
            )

    def test_wrong_params_are_refused(self) -> None:
        def crop(**params: object) -> dict:
            return {"node_id": "c", "op": "trace.crop", "inputs": {"trace": "raw"}, "params": params}

        compile_workspace_graph(_graph(crop(start_s=1e-3)))
        mean = {**crop(start_s=2e-3, stop_s=1e-3), "op": "trace.window_mean"}
        integral = {**crop(sample_period_s=0), "op": "trace.integrate"}
        for node, message in (
            (crop(start_s=1e-3, stop_idx=5), "mixes"),
            (crop(start_s=-1.0), ">= 0"),
            (crop(start_s="x"), ">= 0"),
            (mean, "start_idx < stop_idx"),
            (integral, "must be > 0"),
        ):
            with self.subTest(node), self.assertRaisesRegex(ValueError, message):
                compile_workspace_graph(_graph(node))

    def test_seconds_after_decimating_are_refused(self) -> None:
        decimate = {"node_id": "d", "op": "trace.decimate", "inputs": {"trace": "raw"}, "params": {"target_points": 10}}
        scale = {"node_id": "s", "op": "trace.scale", "inputs": {"trace": "d"}, "params": {}}
        crop = {"node_id": "c", "op": "trace.crop", "inputs": {"trace": "s"}, "params": {"start_s": 1e-3}}
        with self.assertRaisesRegex(ValueError, "trace.decimate"):
            compile_workspace_graph(_graph(decimate, scale, crop))

    def test_an_unresolved_axis_is_retried_soon(self) -> None:
        proc = StreamAnalysisProcess.__new__(StreamAnalysisProcess)
        proc._stream_axis_refresh_s = 60.0  # noqa: SLF001
        workspace = SimpleNamespace(x_axis=_axis(1e5))
        proc._workspaces = {"w": workspace}  # noqa: SLF001
        self.assertEqual(proc._stream_axis_refresh_period_s(), 60.0)  # noqa: SLF001
        workspace.x_axis = UNRESOLVED
        self.assertEqual(proc._stream_axis_refresh_period_s(), 5.0)  # noqa: SLF001


if __name__ == "__main__":
    unittest.main()
