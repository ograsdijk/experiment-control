from __future__ import annotations

import argparse
import bisect
import math
import re
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any, Protocol, cast

import numpy as np
import zmq

from ..capabilities import capabilities_payload, method, param
from ..contracts.messages import parse_chunk_sequence_range
from ..shm.shm_ring import ShmRingReader, ShmRingWriter, now_mono_ns, now_wall_ns
from ..utils.cli_args import (
    add_heartbeat_args,
    add_manager_args,
    add_process_id_arg,
    add_rpc_timeout_arg,
)
from ..utils.rpc_dispatch import RpcDispatchRegistry
from ..utils.yaml_helpers import load_yaml_file
from ..utils.yaml_round_trip import dump_yaml_preserving
from ..utils.zmq_helpers import safe_json_loads
from .manager_client_helper import ManagerClientHelper
from .process_base import ManagedProcessBase
from ..stream_axis import (
    IDENTITY_AXIS,
    ResolvedStreamAxis,
    axis_values,
    resolve_stream_axis,
)
from ..schemas.stream import stream_calls_from_json
from .stream_analysis_fit import (
    FIT_MODEL_CHOICES,
    FitCurve1DState,
    _coerce_trace,
    _gate_open,
    _normalize_fit_param_name,
    _normalize_float,
    _normalize_int,
    _validate_fit_curve_params,
    _validate_fit_from_hist_params,
    execute_fit_curve_1d,
    execute_fit_from_hist_agg,
    execute_fit_param,
    execute_fit_params,
    execute_fit_xhat,
    execute_fit_xhat_dense,
    execute_fit_yhat,
    execute_fit_yhat_dense,
)

Json = dict[str, Any]
SAMPLE_INDEX_INPUT_TOKEN = "__sample_index__"


@dataclass(frozen=True)
class OpSpec:
    input_types: dict[str, str]
    output_type: str
    optional_input_types: dict[str, str] = field(default_factory=dict)
    stateful: bool = False


@dataclass
class NodeSpec:
    node_id: str
    op: str
    params: Json
    inputs: dict[str, str]


@dataclass(frozen=True)
class PublishOutput:
    output_id: str
    node_id: str
    kind: str
    # Presentation only. `output_id` stays the stable programmatic identity;
    # `label` is what a human should read in a UI. Absent means the UI falls
    # back to a name derived from the id.
    label: str | None = None


@dataclass
class CompiledWorkspace:
    workspace_id: str
    enabled: bool
    nodes: dict[str, NodeSpec]
    order: list[str]
    stream_source_node_ids: list[str]
    stream_key: tuple[str, str]
    node_output_types: dict[str, str]
    outputs: list[PublishOutput]


@dataclass
class WorkspaceRuntime:
    compiled: CompiledWorkspace
    raw_config: Json
    node_state: dict[str, Any]
    processed_samples: int = 0
    dropped_samples: int = 0
    revision: int = 1
    etag: str = ""
    # Snapshotted at apply so a workspace's axis cannot change mid-flight.
    x_axis: ResolvedStreamAxis = IDENTITY_AXIS


def _rpc_result_payload(resp: Any) -> Any:
    """Result payload from either RPC envelope shape, or None on failure.

    Device commands routed through the manager return the raw driver-runner
    envelope ``{"id", "status": "OK", "result"}``; manager-level calls and
    manager-level failures use ``{"ok": ..., "error": ...}``. Checking only
    ``ok`` treats every successful device command as a failure -- the bug
    documented in ``hdf_writer._call_optional_device_action_result``.
    """
    if not isinstance(resp, dict):
        return None
    ok = resp.get("ok")
    if ok is None:
        ok = str(resp.get("status", "")).upper() == "OK"
    if not ok:
        return None
    return resp.get("result")


class WorkspaceRevisionConflict(RuntimeError):
    def __init__(
        self,
        *,
        workspace_id: str,
        expected_revision: int | None,
        current_revision: int | None,
    ) -> None:
        message = (
            f"workspace revision conflict for {workspace_id!r}: "
            f"expected {expected_revision!r}, current {current_revision!r}"
        )
        super().__init__(message)
        self.workspace_id = workspace_id
        self.expected_revision = expected_revision
        self.current_revision = current_revision


class _ScanValueGroups:
    """Running per-x accumulators for an auto-range histogram.

    Samples are grouped by x (to 15 significant digits) as they arrive,
    keeping a count and running sums per group, so rebinning at emit time
    costs O(unique x) instead of O(samples). Within a group the sums are
    accumulated in arrival order, exactly as summing the raw samples did.
    """

    __slots__ = ("_width", "_groups", "min_x", "max_x")

    def __init__(self, width: int) -> None:
        self._width = int(width)
        # key -> [x, count, sum_0, ..., sum_{width-1}]
        self._groups: dict[str, list[float]] = {}
        self.min_x: float | None = None
        self.max_x: float | None = None

    def __len__(self) -> int:
        return len(self._groups)

    def clear(self) -> None:
        self._groups.clear()
        self.min_x = None
        self.max_x = None

    def add(self, x: float, values: tuple[float, ...]) -> None:
        key = format(x, ".15g")
        group = self._groups.get(key)
        if group is None:
            group = [x, 0.0] + [0.0] * self._width
            self._groups[key] = group
        group[1] += 1.0
        for index, value in enumerate(values):
            group[2 + index] += value
        if self.min_x is None or x < self.min_x:
            self.min_x = x
        if self.max_x is None or x > self.max_x:
            self.max_x = x

    def sorted_arrays(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return (x, counts, sums[width, groups]) sorted by x."""
        rows = sorted(self._groups.values(), key=lambda group: group[0])
        table = np.asarray(rows, dtype=np.float64).reshape(len(rows), 2 + self._width)
        return (
            table[:, 0],
            table[:, 1].astype(np.int64),
            np.ascontiguousarray(table[:, 2:].T),
        )

    def binned(
        self, max_bin_count: int
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, float, float]:
        """Re-bin the groups into equal-width bins over the sample range.

        Returns (centers, counts, sums[width, bins], x_min, x_max).
        """
        xs, counts, sums = self.sorted_arrays()
        assert self.min_x is not None and self.max_x is not None
        active_bins = max(1, min(int(max_bin_count), len(xs)))
        min_use = self.min_x
        max_use = self.max_x
        if not (max_use > min_use):
            eps = max(abs(min_use) * 1e-9, 1e-9)
            min_use -= eps
            max_use += eps
        frac = np.clip((xs - min_use) / (max_use - min_use), 0.0, 1.0)
        idx = np.minimum(np.floor(frac * active_bins).astype(np.int64), active_bins - 1)
        binned_counts = np.bincount(
            idx, weights=counts.astype(np.float64), minlength=active_bins
        ).astype(np.int64)
        binned_sums = np.stack(
            [np.bincount(idx, weights=row, minlength=active_bins) for row in sums]
        )
        edges = np.linspace(min_use, max_use, active_bins + 1, dtype=np.float64)
        centers = (edges[:-1] + edges[1:]) * 0.5
        return centers, binned_counts, binned_sums, float(min_use), float(max_use)


@dataclass
class BinStatsState:
    auto_range: bool
    max_bin_count: int
    x_min: float | None
    x_max: float | None
    centers: np.ndarray | None
    counts: np.ndarray
    sums: np.ndarray
    sums_sq: np.ndarray
    groups: _ScanValueGroups = field(default_factory=lambda: _ScanValueGroups(2))
    dropped_samples: int = 0
    auto_bins_dirty: bool = False

    @classmethod
    def from_params(cls, params: Json) -> BinStatsState:
        bin_count = _normalize_int(params.get("bin_count"))
        if bin_count is None or bin_count <= 0:
            raise ValueError("aggregate.bin_stats requires bin_count > 0")
        auto_range = _normalize_bool(params.get("auto_range"), default=False)
        if auto_range:
            return cls(
                auto_range=True,
                max_bin_count=int(bin_count),
                x_min=None,
                x_max=None,
                centers=None,
                counts=np.zeros(0, dtype=np.int64),
                sums=np.zeros(0, dtype=np.float64),
                sums_sq=np.zeros(0, dtype=np.float64),
                dropped_samples=0,
                auto_bins_dirty=False,
            )
        x_min = _normalize_float(params.get("x_min"))
        x_max = _normalize_float(params.get("x_max"))
        if x_min is None or x_max is None or x_max <= x_min:
            raise ValueError("aggregate.bin_stats requires x_min < x_max")
        return cls(
            auto_range=False,
            max_bin_count=int(bin_count),
            x_min=float(x_min),
            x_max=float(x_max),
            centers=None,
            counts=np.zeros(int(bin_count), dtype=np.int64),
            sums=np.zeros(int(bin_count), dtype=np.float64),
            sums_sq=np.zeros(int(bin_count), dtype=np.float64),
            dropped_samples=0,
            auto_bins_dirty=False,
        )

    def reset(self) -> None:
        self.x_min = self.x_min if not self.auto_range else None
        self.x_max = self.x_max if not self.auto_range else None
        self.centers = None
        self.counts.fill(0)
        self.sums.fill(0.0)
        self.sums_sq.fill(0.0)
        self.groups.clear()
        if self.auto_range:
            self.counts = np.zeros(0, dtype=np.int64)
            self.sums = np.zeros(0, dtype=np.float64)
            self.sums_sq = np.zeros(0, dtype=np.float64)
        self.dropped_samples = 0
        self.auto_bins_dirty = False

    def update(self, x_raw: Any, y_raw: Any) -> Json:
        last_sample = self.update_sample(x_raw, y_raw)
        return self.payload(last_sample=last_sample)

    def update_sample(self, x_raw: Any, y_raw: Any) -> Json | None:
        x = _normalize_float(x_raw)
        y = _normalize_float(y_raw)
        if x is None or y is None:
            self.dropped_samples += 1
            return None
        if self.auto_range:
            y = float(y)
            self.groups.add(float(x), (y, y * y))
            # For auto-range we avoid re-binning on every sample; defer to emit tick.
            self.auto_bins_dirty = True
            idx = None
            return {"x": float(x), "y": y, "bin_index": idx}

        idx = self._bin_index_runtime(float(x))
        if idx is None:
            self.dropped_samples += 1
            return None
        self.counts[idx] += 1
        self.sums[idx] += float(y)
        self.sums_sq[idx] += float(y) * float(y)
        return {"x": float(x), "y": float(y), "bin_index": idx}

    def _bin_index_runtime(self, x: float) -> int | None:
        if not math.isfinite(x):
            return None
        if self.counts.size <= 0:
            return None
        if self.x_min is None or self.x_max is None:
            return None
        if x < self.x_min or x > self.x_max:
            return None
        span = self.x_max - self.x_min
        if span <= 0:
            return None
        if x == self.x_max:
            return int(self.counts.size) - 1
        frac = (x - self.x_min) / span
        idx = int(frac * int(self.counts.size))
        if idx < 0 or idx >= int(self.counts.size):
            return None
        return idx

    def _recompute_auto_bins(self) -> None:
        groups = self.groups
        if len(groups) == 0:
            self.x_min = None
            self.x_max = None
            self.centers = np.zeros(0, dtype=np.float64)
            self.counts = np.zeros(0, dtype=np.int64)
            self.sums = np.zeros(0, dtype=np.float64)
            self.sums_sq = np.zeros(0, dtype=np.float64)
            return
        if len(groups) <= int(self.max_bin_count):
            centers, counts, sums = groups.sorted_arrays()
            self.x_min = groups.min_x
            self.x_max = groups.max_x
        else:
            centers, counts, sums, self.x_min, self.x_max = groups.binned(
                self.max_bin_count
            )
        self.centers = centers
        self.counts = counts
        self.sums = sums[0]
        self.sums_sq = sums[1]

    def payload(self, *, last_sample: Json | None) -> Json:
        if self.auto_range and self.auto_bins_dirty:
            self._recompute_auto_bins()
            self.auto_bins_dirty = False
        centers_arr = self.centers
        if centers_arr is None:
            if (
                self.counts.size > 0
                and self.x_min is not None
                and self.x_max is not None
            ):
                edges = np.linspace(
                    float(self.x_min),
                    float(self.x_max),
                    int(self.counts.size) + 1,
                    dtype=np.float64,
                )
                centers = (edges[:-1] + edges[1:]) * 0.5
            else:
                centers = np.zeros(0, dtype=np.float64)
        else:
            centers = np.asarray(centers_arr, dtype=np.float64)
        if self.counts.size > 0:
            counts_f = self.counts.astype(np.float64)
            with np.errstate(divide="ignore", invalid="ignore"):
                mean = np.where(self.counts > 0, self.sums / counts_f, np.nan)
                var = np.where(
                    self.counts > 0, self.sums_sq / counts_f - mean * mean, np.nan
                )
                var = np.where(var < 0, 0.0, var)
                std = np.sqrt(var)
                # SEM is undefined for n<=1 (a single sample has no
                # spread). Previously this returned 0 (std=0/sqrt(1)),
                # which falsely communicated "perfectly known mean" to
                # downstream consumers (UI error bars, fit weights).
                # Return NaN so consumers can render "n/a" or skip the
                # bin in weighted fits.
                sem = np.where(self.counts > 1, std / np.sqrt(counts_f), np.nan)
        else:
            mean = np.zeros(0, dtype=np.float64)
            std = np.zeros(0, dtype=np.float64)
            sem = np.zeros(0, dtype=np.float64)
        out: Json = {
            "auto_range": bool(self.auto_range),
            "x_min": float(self.x_min) if self.x_min is not None else None,
            "x_max": float(self.x_max) if self.x_max is not None else None,
            "bin_count": int(self.max_bin_count),
            "active_bin_count": int(self.counts.size),
            "max_bin_count": int(self.max_bin_count),
            "populated_bin_count": int(np.count_nonzero(self.counts)),
            "x_bins": centers.tolist(),
            "count": self.counts.tolist(),
            "mean": mean.tolist(),
            "std": std.tolist(),
            "sem": sem.tolist(),
            "dropped_samples": int(self.dropped_samples),
        }
        if last_sample is not None:
            out["last_sample"] = last_sample
        return _sanitize_json(out)


@dataclass
class BinRatioStatsState:
    auto_range: bool
    max_bin_count: int
    x_min: float | None
    x_max: float | None
    centers: np.ndarray | None
    counts: np.ndarray
    numerator_sums: np.ndarray
    denominator_sums: np.ndarray
    numerator_sums_sq: np.ndarray
    denominator_sums_sq: np.ndarray
    product_sums: np.ndarray
    groups: _ScanValueGroups = field(default_factory=lambda: _ScanValueGroups(5))
    dropped_samples: int = 0
    auto_bins_dirty: bool = False

    @classmethod
    def from_params(cls, params: Json) -> BinRatioStatsState:
        bin_count = _normalize_int(params.get("bin_count"))
        if bin_count is None or bin_count <= 0:
            raise ValueError("aggregate.bin_ratio_stats requires bin_count > 0")
        auto_range = _normalize_bool(params.get("auto_range"), default=False)
        array_size = 0 if auto_range else int(bin_count)
        x_min = None if auto_range else _normalize_float(params.get("x_min"))
        x_max = None if auto_range else _normalize_float(params.get("x_max"))
        if not auto_range and (x_min is None or x_max is None or x_max <= x_min):
            raise ValueError("aggregate.bin_ratio_stats requires x_min < x_max")
        return cls(
            auto_range=auto_range,
            max_bin_count=int(bin_count),
            x_min=x_min,
            x_max=x_max,
            centers=None,
            counts=np.zeros(array_size, dtype=np.int64),
            numerator_sums=np.zeros(array_size, dtype=np.float64),
            denominator_sums=np.zeros(array_size, dtype=np.float64),
            numerator_sums_sq=np.zeros(array_size, dtype=np.float64),
            denominator_sums_sq=np.zeros(array_size, dtype=np.float64),
            product_sums=np.zeros(array_size, dtype=np.float64),
        )

    def reset(self) -> None:
        if self.auto_range:
            self.x_min = None
            self.x_max = None
            self.centers = None
        for array in self._accumulator_arrays():
            array.fill(0)
        if self.auto_range:
            self._replace_accumulators(0)
        self.groups.clear()
        self.dropped_samples = 0
        self.auto_bins_dirty = False

    def _accumulator_arrays(self) -> tuple[np.ndarray, ...]:
        return (
            self.counts,
            self.numerator_sums,
            self.denominator_sums,
            self.numerator_sums_sq,
            self.denominator_sums_sq,
            self.product_sums,
        )

    def _replace_accumulators(self, size: int) -> None:
        self.counts = np.zeros(size, dtype=np.int64)
        self.numerator_sums = np.zeros(size, dtype=np.float64)
        self.denominator_sums = np.zeros(size, dtype=np.float64)
        self.numerator_sums_sq = np.zeros(size, dtype=np.float64)
        self.denominator_sums_sq = np.zeros(size, dtype=np.float64)
        self.product_sums = np.zeros(size, dtype=np.float64)

    def update_sample(
        self, x_raw: Any, numerator_raw: Any, denominator_raw: Any
    ) -> Json | None:
        x = _normalize_float(x_raw)
        numerator = _normalize_float(numerator_raw)
        denominator = _normalize_float(denominator_raw)
        if x is None or numerator is None or denominator is None:
            self.dropped_samples += 1
            return None
        if self.auto_range:
            self.groups.add(
                x,
                (
                    numerator,
                    denominator,
                    numerator * numerator,
                    denominator * denominator,
                    numerator * denominator,
                ),
            )
            self.auto_bins_dirty = True
            return {
                "x": x,
                "numerator": numerator,
                "denominator": denominator,
                "bin_index": None,
            }
        idx = self._bin_index_runtime(x)
        if idx is None:
            self.dropped_samples += 1
            return None
        self._add_to_bin(idx, numerator, denominator)
        return {
            "x": x,
            "numerator": numerator,
            "denominator": denominator,
            "bin_index": idx,
        }

    def _bin_index_runtime(self, x: float) -> int | None:
        if self.counts.size <= 0 or self.x_min is None or self.x_max is None:
            return None
        if x < self.x_min or x > self.x_max:
            return None
        if x == self.x_max:
            return int(self.counts.size) - 1
        span = self.x_max - self.x_min
        if span <= 0:
            return None
        idx = int(((x - self.x_min) / span) * int(self.counts.size))
        return idx if 0 <= idx < int(self.counts.size) else None

    def _add_to_bin(self, idx: int, numerator: float, denominator: float) -> None:
        self.counts[idx] += 1
        self.numerator_sums[idx] += numerator
        self.denominator_sums[idx] += denominator
        self.numerator_sums_sq[idx] += numerator * numerator
        self.denominator_sums_sq[idx] += denominator * denominator
        self.product_sums[idx] += numerator * denominator

    def _recompute_auto_bins(self) -> None:
        groups = self.groups
        if len(groups) == 0:
            self.x_min = None
            self.x_max = None
            self.centers = np.zeros(0, dtype=np.float64)
            self._replace_accumulators(0)
            return
        if len(groups) <= self.max_bin_count:
            centers, counts, sums = groups.sorted_arrays()
            self.x_min = groups.min_x
            self.x_max = groups.max_x
        else:
            centers, counts, sums, self.x_min, self.x_max = groups.binned(
                self.max_bin_count
            )
        self.centers = centers
        self.counts = counts
        (
            self.numerator_sums,
            self.denominator_sums,
            self.numerator_sums_sq,
            self.denominator_sums_sq,
            self.product_sums,
        ) = (np.array(row) for row in sums)

    def payload(self, *, last_sample: Json | None) -> Json:
        if self.auto_range and self.auto_bins_dirty:
            self._recompute_auto_bins()
            self.auto_bins_dirty = False
        centers = self.centers
        if (
            centers is None
            and self.counts.size
            and self.x_min is not None
            and self.x_max is not None
        ):
            edges = np.linspace(
                self.x_min, self.x_max, int(self.counts.size) + 1, dtype=np.float64
            )
            centers = (edges[:-1] + edges[1:]) * 0.5
        if centers is None:
            centers = np.zeros(0, dtype=np.float64)
        counts_f = self.counts.astype(np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            numerator_mean = np.where(
                self.counts > 0, self.numerator_sums / counts_f, np.nan
            )
            denominator_mean = np.where(
                self.counts > 0, self.denominator_sums / counts_f, np.nan
            )
            numerator_var = np.where(
                self.counts > 0,
                self.numerator_sums_sq / counts_f - numerator_mean**2,
                np.nan,
            )
            denominator_var = np.where(
                self.counts > 0,
                self.denominator_sums_sq / counts_f - denominator_mean**2,
                np.nan,
            )
            covariance = np.where(
                self.counts > 0,
                self.product_sums / counts_f - numerator_mean * denominator_mean,
                np.nan,
            )
            numerator_var = np.maximum(numerator_var, 0.0)
            denominator_var = np.maximum(denominator_var, 0.0)
            valid = (self.counts > 0) & (denominator_mean != 0.0)
            ratio_mean = np.where(valid, numerator_mean / denominator_mean, np.nan)
            ratio_var = (
                numerator_var / denominator_mean**2
                + numerator_mean**2 * denominator_var / denominator_mean**4
                - 2.0 * numerator_mean * covariance / denominator_mean**3
            )
            ratio_var = np.where(valid, np.maximum(ratio_var, 0.0), np.nan)
            ratio_std = np.sqrt(ratio_var)
            ratio_sem = np.where(self.counts > 1, ratio_std / np.sqrt(counts_f), np.nan)
        valid_counts = np.where(valid, self.counts, 0)
        out: Json = {
            "auto_range": self.auto_range,
            "x_min": self.x_min,
            "x_max": self.x_max,
            "bin_count": self.max_bin_count,
            "active_bin_count": int(self.counts.size),
            "max_bin_count": self.max_bin_count,
            "populated_bin_count": int(np.count_nonzero(valid_counts)),
            "x_bins": centers.tolist(),
            "count": valid_counts.tolist(),
            "mean": ratio_mean.tolist(),
            "std": ratio_std.tolist(),
            "sem": ratio_sem.tolist(),
            "numerator_mean": numerator_mean.tolist(),
            "denominator_mean": denominator_mean.tolist(),
            "covariance": covariance.tolist(),
            "dropped_samples": self.dropped_samples,
            "uncertainty_assumption": "paired_delta_method",
        }
        if last_sample is not None:
            out["last_sample"] = last_sample
        return _sanitize_json(out)


@dataclass
class Bin2DStatsState:
    x_auto_range: bool
    y_auto_range: bool
    x_max_bin_count: int
    y_max_bin_count: int
    x_min: float | None
    x_max: float | None
    y_min: float | None
    y_max: float | None
    counts: np.ndarray
    sums: np.ndarray
    sums_sq: np.ndarray
    mins: np.ndarray
    maxs: np.ndarray
    samples_x: list[float]
    samples_y: list[float]
    samples_z: list[float]
    dropped_samples: int = 0
    _invalid_sample_count: int = 0
    auto_bins_dirty: bool = False

    @classmethod
    def from_params(cls, params: Json) -> Bin2DStatsState:
        x_bin_count = _normalize_int(params.get("x_bin_count"))
        y_bin_count = _normalize_int(params.get("y_bin_count"))
        if x_bin_count is None or x_bin_count <= 0:
            raise ValueError("aggregate.bin2d_stats requires x_bin_count > 0")
        if y_bin_count is None or y_bin_count <= 0:
            raise ValueError("aggregate.bin2d_stats requires y_bin_count > 0")
        x_auto_range = _normalize_bool(params.get("x_auto_range"), default=False)
        y_auto_range = _normalize_bool(params.get("y_auto_range"), default=False)
        x_min = _normalize_float(params.get("x_min"))
        x_max = _normalize_float(params.get("x_max"))
        y_min = _normalize_float(params.get("y_min"))
        y_max = _normalize_float(params.get("y_max"))
        if not x_auto_range and (x_min is None or x_max is None or x_max <= x_min):
            raise ValueError("aggregate.bin2d_stats requires x_min < x_max")
        if not y_auto_range and (y_min is None or y_max is None or y_max <= y_min):
            raise ValueError("aggregate.bin2d_stats requires y_min < y_max")
        if x_auto_range:
            x_min_value = None
            x_max_value = None
        else:
            assert x_min is not None and x_max is not None
            x_min_value = float(x_min)
            x_max_value = float(x_max)
        if y_auto_range:
            y_min_value = None
            y_max_value = None
        else:
            assert y_min is not None and y_max is not None
            y_min_value = float(y_min)
            y_max_value = float(y_max)

        init_x_bins = 0 if x_auto_range or y_auto_range else int(x_bin_count)
        init_y_bins = 0 if x_auto_range or y_auto_range else int(y_bin_count)
        shape = (init_x_bins, init_y_bins)
        mins = np.full(shape, np.inf, dtype=np.float64)
        maxs = np.full(shape, -np.inf, dtype=np.float64)
        return cls(
            x_auto_range=x_auto_range,
            y_auto_range=y_auto_range,
            x_max_bin_count=int(x_bin_count),
            y_max_bin_count=int(y_bin_count),
            x_min=x_min_value,
            x_max=x_max_value,
            y_min=y_min_value,
            y_max=y_max_value,
            counts=np.zeros(shape, dtype=np.int64),
            sums=np.zeros(shape, dtype=np.float64),
            sums_sq=np.zeros(shape, dtype=np.float64),
            mins=mins,
            maxs=maxs,
            samples_x=[],
            samples_y=[],
            samples_z=[],
            dropped_samples=0,
            _invalid_sample_count=0,
            auto_bins_dirty=False,
        )

    def reset(self) -> None:
        if self.x_auto_range:
            self.x_min = None
            self.x_max = None
        if self.y_auto_range:
            self.y_min = None
            self.y_max = None
        self.counts = np.zeros_like(self.counts)
        self.sums = np.zeros_like(self.sums)
        self.sums_sq = np.zeros_like(self.sums_sq)
        self.mins = np.full(self.counts.shape, np.inf, dtype=np.float64)
        self.maxs = np.full(self.counts.shape, -np.inf, dtype=np.float64)
        self.samples_x.clear()
        self.samples_y.clear()
        self.samples_z.clear()
        if self.x_auto_range or self.y_auto_range:
            self.counts = np.zeros((0, 0), dtype=np.int64)
            self.sums = np.zeros((0, 0), dtype=np.float64)
            self.sums_sq = np.zeros((0, 0), dtype=np.float64)
            self.mins = np.full((0, 0), np.inf, dtype=np.float64)
            self.maxs = np.full((0, 0), -np.inf, dtype=np.float64)
        self.dropped_samples = 0
        self._invalid_sample_count = 0
        self.auto_bins_dirty = False

    def update(self, x_raw: Any, y_raw: Any, z_raw: Any) -> Json:
        last_sample = self.update_sample(x_raw, y_raw, z_raw)
        return self.payload(last_sample=last_sample)

    @staticmethod
    def _bin_index_runtime(
        value: float, lo: float | None, hi: float | None, bins: int
    ) -> int | None:
        if not math.isfinite(value):
            return None
        if lo is None or hi is None:
            return None
        if bins <= 0:
            return None
        if value < lo or value > hi:
            return None
        span = hi - lo
        if span <= 0:
            return None
        if value == hi:
            return bins - 1
        frac = (value - lo) / span
        idx = int(frac * bins)
        if idx < 0 or idx >= bins:
            return None
        return idx

    def update_sample(self, x_raw: Any, y_raw: Any, z_raw: Any) -> Json | None:
        x = _normalize_float(x_raw)
        y = _normalize_float(y_raw)
        z = _normalize_float(z_raw)
        if x is None or y is None or z is None:
            self._invalid_sample_count += 1
            self.dropped_samples += 1
            return None

        if self.x_auto_range or self.y_auto_range:
            self.samples_x.append(float(x))
            self.samples_y.append(float(y))
            self.samples_z.append(float(z))
            self.auto_bins_dirty = True
            return {
                "x": float(x),
                "y": float(y),
                "z": float(z),
                "bin_x": None,
                "bin_y": None,
            }

        x_bins = int(self.counts.shape[0])
        y_bins = int(self.counts.shape[1])
        idx_x = self._bin_index_runtime(float(x), self.x_min, self.x_max, x_bins)
        idx_y = self._bin_index_runtime(float(y), self.y_min, self.y_max, y_bins)
        if idx_x is None or idx_y is None:
            self.dropped_samples += 1
            return None
        self.counts[idx_x, idx_y] += 1
        self.sums[idx_x, idx_y] += float(z)
        self.sums_sq[idx_x, idx_y] += float(z) * float(z)
        self.mins[idx_x, idx_y] = min(self.mins[idx_x, idx_y], float(z))
        self.maxs[idx_x, idx_y] = max(self.maxs[idx_x, idx_y], float(z))
        return {
            "x": float(x),
            "y": float(y),
            "z": float(z),
            "bin_x": idx_x,
            "bin_y": idx_y,
        }

    def _range_from_samples(
        self,
        values: np.ndarray,
        *,
        axis: str,
        auto: bool,
        fixed_min: float | None,
        fixed_max: float | None,
    ) -> tuple[float | None, float | None, int]:
        if axis not in {"x", "y"}:
            raise ValueError("axis must be 'x' or 'y'")
        max_bins = self.x_max_bin_count if axis == "x" else self.y_max_bin_count
        if values.size <= 0:
            if auto:
                return None, None, 0
            return fixed_min, fixed_max, 0
        if auto:
            lo = float(np.min(values))
            hi = float(np.max(values))
            if not (hi > lo):
                eps = max(abs(lo) * 1e-9, 1e-9)
                lo -= eps
                hi += eps
            unique_count = len({format(float(v), ".15g") for v in values.tolist()})
            active_bins = max(1, min(int(max_bins), int(unique_count)))
            return lo, hi, active_bins
        if fixed_min is None or fixed_max is None or fixed_max <= fixed_min:
            return None, None, 0
        return float(fixed_min), float(fixed_max), int(max_bins)

    def _recompute_auto_bins(self) -> None:
        if not self.samples_x:
            self.x_min = None if self.x_auto_range else self.x_min
            self.x_max = None if self.x_auto_range else self.x_max
            self.y_min = None if self.y_auto_range else self.y_min
            self.y_max = None if self.y_auto_range else self.y_max
            self.counts = np.zeros((0, 0), dtype=np.int64)
            self.sums = np.zeros((0, 0), dtype=np.float64)
            self.sums_sq = np.zeros((0, 0), dtype=np.float64)
            self.mins = np.full((0, 0), np.inf, dtype=np.float64)
            self.maxs = np.full((0, 0), -np.inf, dtype=np.float64)
            self.dropped_samples = int(self._invalid_sample_count)
            return

        xs = np.asarray(self.samples_x, dtype=np.float64)
        ys = np.asarray(self.samples_y, dtype=np.float64)
        zs = np.asarray(self.samples_z, dtype=np.float64)
        if xs.size <= 0 or ys.size <= 0 or zs.size <= 0:
            self.counts = np.zeros((0, 0), dtype=np.int64)
            self.sums = np.zeros((0, 0), dtype=np.float64)
            self.sums_sq = np.zeros((0, 0), dtype=np.float64)
            self.mins = np.full((0, 0), np.inf, dtype=np.float64)
            self.maxs = np.full((0, 0), -np.inf, dtype=np.float64)
            self.dropped_samples = int(self._invalid_sample_count)
            return

        x_min_use, x_max_use, x_bins = self._range_from_samples(
            xs,
            axis="x",
            auto=self.x_auto_range,
            fixed_min=self.x_min,
            fixed_max=self.x_max,
        )
        y_min_use, y_max_use, y_bins = self._range_from_samples(
            ys,
            axis="y",
            auto=self.y_auto_range,
            fixed_min=self.y_min,
            fixed_max=self.y_max,
        )
        if (
            x_bins <= 0
            or y_bins <= 0
            or x_min_use is None
            or x_max_use is None
            or y_min_use is None
            or y_max_use is None
        ):
            self.counts = np.zeros((0, 0), dtype=np.int64)
            self.sums = np.zeros((0, 0), dtype=np.float64)
            self.sums_sq = np.zeros((0, 0), dtype=np.float64)
            self.mins = np.full((0, 0), np.inf, dtype=np.float64)
            self.maxs = np.full((0, 0), -np.inf, dtype=np.float64)
            self.dropped_samples = int(self._invalid_sample_count + xs.size)
            return

        x_span = x_max_use - x_min_use
        y_span = y_max_use - y_min_use
        x_frac = (xs - x_min_use) / x_span
        y_frac = (ys - y_min_use) / y_span
        valid = (
            np.isfinite(xs)
            & np.isfinite(ys)
            & np.isfinite(zs)
            & (x_frac >= 0.0)
            & (x_frac <= 1.0)
            & (y_frac >= 0.0)
            & (y_frac <= 1.0)
        )
        x_idx = np.minimum(
            np.floor(np.clip(x_frac, 0.0, 1.0) * x_bins).astype(np.int64), x_bins - 1
        )
        y_idx = np.minimum(
            np.floor(np.clip(y_frac, 0.0, 1.0) * y_bins).astype(np.int64), y_bins - 1
        )

        counts = np.zeros((x_bins, y_bins), dtype=np.int64)
        sums = np.zeros((x_bins, y_bins), dtype=np.float64)
        sums_sq = np.zeros((x_bins, y_bins), dtype=np.float64)
        mins = np.full((x_bins, y_bins), np.inf, dtype=np.float64)
        maxs = np.full((x_bins, y_bins), -np.inf, dtype=np.float64)

        if np.any(valid):
            xv = x_idx[valid]
            yv = y_idx[valid]
            zv = zs[valid]
            np.add.at(counts, (xv, yv), 1)
            np.add.at(sums, (xv, yv), zv)
            np.add.at(sums_sq, (xv, yv), zv * zv)
            for bx, by, v in zip(
                xv.tolist(),
                yv.tolist(),
                zv.tolist(),
                strict=False,
            ):
                mins[bx, by] = min(mins[bx, by], float(v))
                maxs[bx, by] = max(maxs[bx, by], float(v))

        self.x_min = float(x_min_use)
        self.x_max = float(x_max_use)
        self.y_min = float(y_min_use)
        self.y_max = float(y_max_use)
        self.counts = counts
        self.sums = sums
        self.sums_sq = sums_sq
        self.mins = mins
        self.maxs = maxs
        dropped_from_range = int(np.count_nonzero(~valid))
        self.dropped_samples = int(self._invalid_sample_count + dropped_from_range)

    def payload(self, *, last_sample: Json | None) -> Json:
        if (self.x_auto_range or self.y_auto_range) and self.auto_bins_dirty:
            self._recompute_auto_bins()
            self.auto_bins_dirty = False

        x_bins = int(self.counts.shape[0])
        y_bins = int(self.counts.shape[1])
        if (
            x_bins > 0
            and y_bins > 0
            and self.x_min is not None
            and self.x_max is not None
        ):
            x_edges = np.linspace(
                float(self.x_min), float(self.x_max), x_bins + 1, dtype=np.float64
            )
            x_centers = (x_edges[:-1] + x_edges[1:]) * 0.5
        else:
            x_centers = np.zeros(0, dtype=np.float64)
        if (
            x_bins > 0
            and y_bins > 0
            and self.y_min is not None
            and self.y_max is not None
        ):
            y_edges = np.linspace(
                float(self.y_min), float(self.y_max), y_bins + 1, dtype=np.float64
            )
            y_centers = (y_edges[:-1] + y_edges[1:]) * 0.5
        else:
            y_centers = np.zeros(0, dtype=np.float64)

        counts_f = (
            self.counts.astype(np.float64, copy=False)
            if self.counts.size > 0
            else np.zeros((0, 0), dtype=np.float64)
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            mean = np.where(self.counts > 0, self.sums / counts_f, np.nan)
            var = np.where(
                self.counts > 0, self.sums_sq / counts_f - mean * mean, np.nan
            )
            var = np.where(var < 0, 0.0, var)
            std = np.sqrt(var)
            # SEM is undefined for n<=1 — see the 1D BinStatsState.payload
            # comment for rationale. Return NaN so consumers don't read
            # a single-sample bin as a perfectly-known mean.
            sem = np.where(self.counts > 1, std / np.sqrt(counts_f), np.nan)
            min_grid = np.where(self.counts > 0, self.mins, np.nan)
            max_grid = np.where(self.counts > 0, self.maxs, np.nan)

        out: Json = {
            "x_auto_range": bool(self.x_auto_range),
            "y_auto_range": bool(self.y_auto_range),
            "x_min": float(self.x_min) if self.x_min is not None else None,
            "x_max": float(self.x_max) if self.x_max is not None else None,
            "y_min": float(self.y_min) if self.y_min is not None else None,
            "y_max": float(self.y_max) if self.y_max is not None else None,
            "x_bin_count": int(self.x_max_bin_count),
            "y_bin_count": int(self.y_max_bin_count),
            "x_active_bin_count": int(x_bins),
            "y_active_bin_count": int(y_bins),
            "x_max_bin_count": int(self.x_max_bin_count),
            "y_max_bin_count": int(self.y_max_bin_count),
            "populated_bin_count": int(np.count_nonzero(self.counts)),
            "x_bins": x_centers.tolist(),
            "y_bins": y_centers.tolist(),
            "count": self.counts.tolist(),
            "sum": self.sums.tolist(),
            "mean": mean.tolist(),
            "std": std.tolist(),
            "sem": sem.tolist(),
            "min": min_grid.tolist(),
            "max": max_grid.tolist(),
            "dropped_samples": int(self.dropped_samples),
        }
        if last_sample is not None:
            out["last_sample"] = last_sample
        return _sanitize_json(out)


@dataclass
class TraceRollingMeanState:
    window_traces: int
    traces: deque[np.ndarray]
    sum_trace: np.ndarray | None

    @classmethod
    def from_params(cls, params: Json) -> TraceRollingMeanState:
        window = _normalize_int(params.get("window_traces"))
        if window is None or window <= 0:
            raise ValueError("trace.rolling_mean requires window_traces > 0")
        return cls(
            window_traces=int(window),
            traces=deque(),
            sum_trace=None,
        )

    def reset(self) -> None:
        self.traces.clear()
        self.sum_trace = None

    def update(self, trace_raw: Any) -> np.ndarray | None:
        trace = _coerce_trace(trace_raw)
        if trace is None:
            return None
        trace = trace.astype(np.float64, copy=False)
        if trace.size <= 0:
            return np.asarray([], dtype=np.float64)
        if self.window_traces <= 1:
            return trace
        if self.sum_trace is None or int(self.sum_trace.size) != int(trace.size):
            self.traces.clear()
            self.sum_trace = np.zeros(int(trace.size), dtype=np.float64)
        incoming = trace.astype(np.float64, copy=True)
        assert self.sum_trace is not None
        if len(self.traces) >= int(self.window_traces):
            oldest = self.traces.popleft()
            self.sum_trace -= oldest
        self.traces.append(incoming)
        self.sum_trace += incoming
        denom = max(1, len(self.traces))
        return self.sum_trace / float(denom)


@dataclass
class TraceBlockAverageState:
    """Non-overlapping average of `block_traces` consecutive traces.

    Distinct from `trace.rolling_mean`, which slides by one trace and so emits
    a new -- but heavily correlated -- output every frame. Here each input
    trace contributes to exactly one output, which is what makes consecutive
    fits statistically independent and their stderrs meaningful.

    Output semantics: the most recently *completed* block average, held until
    the next block completes, so panels stay steady between blocks and the
    fit result updates once per block. `None` until the first block is full --
    a partial average has the wrong noise level to fit.
    """

    block_traces: int
    sum_trace: np.ndarray | None
    count: int
    last_average: np.ndarray | None
    blocks_completed: int

    @classmethod
    def from_params(cls, params: Json) -> TraceBlockAverageState:
        block = _normalize_int(params.get("block_traces"))
        if block is None or block <= 0:
            raise ValueError("trace.block_average requires block_traces > 0")
        return cls(
            block_traces=int(block),
            sum_trace=None,
            count=0,
            last_average=None,
            blocks_completed=0,
        )

    def reset(self) -> None:
        self.sum_trace = None
        self.count = 0
        self.last_average = None
        self.blocks_completed = 0

    def update(self, trace_raw: Any) -> np.ndarray | None:
        trace = _coerce_trace(trace_raw)
        if trace is None:
            return self.last_average
        trace = trace.astype(np.float64, copy=False)
        if trace.size <= 0:
            return np.asarray([], dtype=np.float64)
        if self.block_traces <= 1:
            self.last_average = trace.astype(np.float64, copy=True)
            self.blocks_completed += 1
            return self.last_average
        if self.sum_trace is None or int(self.sum_trace.size) != int(trace.size):
            # A shape change means the digitizer was reconfigured; averaging
            # across it would splice unrelated records together.
            self.sum_trace = np.zeros(int(trace.size), dtype=np.float64)
            self.count = 0
            self.last_average = None
        self.sum_trace += trace
        self.count += 1
        if self.count >= int(self.block_traces):
            self.last_average = self.sum_trace / float(self.count)
            self.sum_trace = np.zeros(int(trace.size), dtype=np.float64)
            self.count = 0
            self.blocks_completed += 1
        return self.last_average


OPS: dict[str, OpSpec] = {
    "source.stream": OpSpec(input_types={}, output_type="trace", stateful=False),
    "source.records": OpSpec(input_types={}, output_type="record", stateful=False),
    "source.context_field": OpSpec(
        input_types={}, output_type="scalar", stateful=False
    ),
    "source.telemetry_nearest": OpSpec(
        input_types={}, output_type="scalar", stateful=False
    ),
    "scalar.add": OpSpec(
        input_types={"a": "scalar", "b": "scalar"}, output_type="scalar", stateful=False
    ),
    "scalar.subtract": OpSpec(
        input_types={"a": "scalar", "b": "scalar"}, output_type="scalar", stateful=False
    ),
    "scalar.multiply": OpSpec(
        input_types={"a": "scalar", "b": "scalar"}, output_type="scalar", stateful=False
    ),
    "scalar.divide": OpSpec(
        input_types={"a": "scalar", "b": "scalar"}, output_type="scalar", stateful=False
    ),
    "scalar.threshold": OpSpec(
        input_types={"x": "scalar"}, output_type="scalar", stateful=False
    ),
    "record.field": OpSpec(
        input_types={"record": "record"}, output_type="scalar", stateful=False
    ),
    "record.filter_eq": OpSpec(
        input_types={"record": "record"}, output_type="scalar", stateful=False
    ),
    "trace.divide": OpSpec(
        input_types={"a": "trace", "b": "trace"}, output_type="trace", stateful=False
    ),
    "trace.add_scalar": OpSpec(
        input_types={"trace": "trace", "scalar": "scalar"},
        output_type="trace",
        stateful=False,
    ),
    "trace.subtract_scalar": OpSpec(
        input_types={"trace": "trace", "scalar": "scalar"},
        output_type="trace",
        stateful=False,
    ),
    "trace.multiply_scalar": OpSpec(
        input_types={"trace": "trace", "scalar": "scalar"},
        output_type="trace",
        stateful=False,
    ),
    "trace.divide_scalar": OpSpec(
        input_types={"trace": "trace", "scalar": "scalar"},
        output_type="trace",
        stateful=False,
    ),
    "trace.rolling_mean": OpSpec(
        input_types={"trace": "trace"},
        output_type="trace",
        stateful=True,
    ),
    "trace.block_average": OpSpec(
        input_types={"trace": "trace"},
        output_type="trace",
        stateful=True,
    ),
    "trace.decimate": OpSpec(
        input_types={"trace": "trace"},
        output_type="trace",
        stateful=False,
    ),
    "trace.crop": OpSpec(
        input_types={"trace": "trace"}, output_type="trace", stateful=False
    ),
    "trace.gate": OpSpec(
        input_types={"trace": "trace"},
        output_type="trace",
        optional_input_types={"gate": "scalar"},
        stateful=False,
    ),
    "trace.window_mean": OpSpec(
        input_types={"trace": "trace"}, output_type="scalar", stateful=False
    ),
    "trace.scale": OpSpec(
        input_types={"trace": "trace"}, output_type="trace", stateful=False
    ),
    "trace.subtract_background": OpSpec(
        input_types={"trace": "trace"}, output_type="trace", stateful=False
    ),
    "trace.integrate": OpSpec(
        input_types={"trace": "trace"}, output_type="scalar", stateful=False
    ),
    "fit.curve_1d": OpSpec(
        input_types={"x": "trace", "y": "trace"},
        output_type="fit_1d",
        optional_input_types={"gate": "scalar"},
        stateful=True,
    ),
    "fit.yhat": OpSpec(
        input_types={"fit": "fit_1d"}, output_type="trace", stateful=False
    ),
    "fit.xhat": OpSpec(
        input_types={"fit": "fit_1d"}, output_type="trace", stateful=False
    ),
    "fit.yhat_dense": OpSpec(
        input_types={"fit": "fit_1d"}, output_type="trace", stateful=False
    ),
    "fit.xhat_dense": OpSpec(
        input_types={"fit": "fit_1d"}, output_type="trace", stateful=False
    ),
    "fit.param": OpSpec(
        input_types={"fit": "fit_1d"}, output_type="scalar", stateful=False
    ),
    "fit.params": OpSpec(
        input_types={"fit": "fit_1d"}, output_type="params_map", stateful=False
    ),
    "fit.from_hist_agg": OpSpec(
        input_types={"hist": "hist_agg"},
        output_type="fit_1d",
        optional_input_types={"gate": "scalar"},
        stateful=True,
    ),
    "aggregate.bin_stats": OpSpec(
        input_types={"x": "scalar", "y": "scalar"},
        output_type="hist_agg",
        optional_input_types={"gate": "scalar"},
        stateful=True,
    ),
    "aggregate.bin_ratio_stats": OpSpec(
        input_types={
            "x": "scalar",
            "numerator": "scalar",
            "denominator": "scalar",
        },
        output_type="hist_agg",
        optional_input_types={"gate": "scalar"},
        stateful=True,
    ),
    "hist.divide": OpSpec(
        input_types={"numerator": "hist_agg", "denominator": "hist_agg"},
        output_type="hist_agg",
        stateful=False,
    ),
    "aggregate.bin2d_stats": OpSpec(
        input_types={"x": "scalar", "y": "scalar", "z": "scalar"},
        output_type="hist2d",
        optional_input_types={"gate": "scalar"},
        stateful=True,
    ),
}


BASELINE_MODE_CHOICES: list[Json] = [
    {"value": "none", "label": "none"},
    {"value": "constant", "label": "constant"},
    {"value": "linear", "label": "linear"},
]

HIST_Y_SOURCE_CHOICES: list[Json] = [
    {"value": "mean", "label": "mean"},
    {"value": "std", "label": "std"},
    {"value": "sem", "label": "sem"},
    {"value": "count", "label": "count"},
]

HIST_SIGMA_SOURCE_CHOICES: list[Json] = [
    {"value": "sem", "label": "sem"},
    {"value": "std", "label": "std"},
    {"value": "none", "label": "none"},
]

FIT_PARAM_FIELD_CHOICES: list[Json] = [
    {"value": "value", "label": "value"},
    {"value": "stderr", "label": "stderr"},
]


OP_PARAM_SCHEMAS: dict[str, list[Json]] = {
    "source.stream": [
        {"name": "device_id", "kind": "string", "required": True},
        {"name": "stream", "kind": "string", "required": True},
        {
            "name": "channel_mode",
            "kind": "string",
            "required": False,
            "default": "single",
        },
        {"name": "channel_index", "kind": "integer", "required": False, "default": 0},
        {
            "name": "channel_indices",
            "kind": "string",
            "required": False,
            "default": "",
        },
    ],
    "source.context_field": [
        {"name": "field", "kind": "string", "required": True},
    ],
    "source.records": [
        {"name": "device_id", "kind": "string", "required": True},
        {"name": "stream", "kind": "string", "required": True},
    ],
    "source.telemetry_nearest": [
        {"name": "device_id", "kind": "string", "required": True},
        {"name": "signal", "kind": "string", "required": True},
        {"name": "max_dt_s", "kind": "number", "required": False, "default": 2.0},
    ],
    "scalar.threshold": [
        {"name": "threshold", "kind": "number", "required": True},
        {"name": "mode", "kind": "string", "required": False, "default": "gt"},
    ],
    "record.field": [
        {"name": "field", "kind": "string", "required": True},
    ],
    "record.filter_eq": [
        {"name": "field", "kind": "string", "required": True},
        {"name": "value", "kind": "number", "required": True},
    ],
    "trace.rolling_mean": [
        {"name": "window_traces", "kind": "integer", "required": True, "default": 1},
    ],
    "trace.block_average": [
        {"name": "block_traces", "kind": "integer", "required": True, "default": 1},
    ],
    "trace.decimate": [
        {"name": "method", "kind": "string", "required": False, "default": "minmax"},
        {"name": "target_points", "kind": "integer", "required": True},
    ],
    "trace.crop": [
        {"name": "start_idx", "kind": "integer", "required": False, "default": 0},
        {"name": "stop_idx", "kind": "integer", "required": False},
        {"name": "start_s", "kind": "number", "required": False},
        {"name": "stop_s", "kind": "number", "required": False},
    ],
    "trace.window_mean": [
        {"name": "start_idx", "kind": "integer", "required": False},
        {"name": "stop_idx", "kind": "integer", "required": False},
        {"name": "start_s", "kind": "number", "required": False},
        {"name": "stop_s", "kind": "number", "required": False},
    ],
    "trace.scale": [
        {"name": "factor", "kind": "number", "required": False, "default": 1.0},
    ],
    "trace.subtract_background": [
        {"name": "bg_start_idx", "kind": "integer", "required": False},
        {"name": "bg_stop_idx", "kind": "integer", "required": False},
        {"name": "bg_start_s", "kind": "number", "required": False},
        {"name": "bg_stop_s", "kind": "number", "required": False},
    ],
    "trace.integrate": [
        {"name": "sample_period_s", "kind": "number", "required": False},
    ],
    "fit.curve_1d": [
        {
            "name": "model",
            "kind": "string",
            "required": False,
            "default": "gaussian",
            "choices": list(FIT_MODEL_CHOICES),
        },
        {
            "name": "baseline_mode",
            "kind": "string",
            "required": False,
            "default": "none",
            "choices": list(BASELINE_MODE_CHOICES),
        },
        {"name": "every_n", "kind": "integer", "required": False, "default": 1},
        {"name": "sigma_y", "kind": "number", "required": False},
        {"name": "dense_eval_points", "kind": "integer", "required": False},
        {"name": "t0_s", "kind": "number", "required": False, "default": 0.0},
    ],
    "fit.yhat": [],
    "fit.xhat": [],
    "fit.yhat_dense": [],
    "fit.xhat_dense": [],
    "fit.param": [
        {"name": "name", "kind": "string", "required": False, "default": "center"},
        {
            "name": "field",
            "kind": "string",
            "required": False,
            "default": "value",
            "choices": list(FIT_PARAM_FIELD_CHOICES),
        },
    ],
    "fit.params": [],
    "fit.from_hist_agg": [
        {
            "name": "y_source",
            "kind": "string",
            "required": False,
            "default": "mean",
            "choices": list(HIST_Y_SOURCE_CHOICES),
        },
        {
            "name": "model",
            "kind": "string",
            "required": False,
            "default": "gaussian",
            "choices": list(FIT_MODEL_CHOICES),
        },
        {
            "name": "baseline_mode",
            "kind": "string",
            "required": False,
            "default": "none",
            "choices": list(BASELINE_MODE_CHOICES),
        },
        {"name": "every_n", "kind": "integer", "required": False, "default": 1},
        {"name": "sigma_y", "kind": "number", "required": False},
        {"name": "dense_eval_points", "kind": "integer", "required": False},
        {"name": "t0_s", "kind": "number", "required": False, "default": 0.0},
        {
            "name": "chi2_sigma_source",
            "kind": "string",
            "required": False,
            "default": "sem",
            "choices": list(HIST_SIGMA_SOURCE_CHOICES),
        },
        {"name": "min_count", "kind": "integer", "required": False, "default": 1},
        {"name": "x_min", "kind": "number", "required": False},
        {"name": "x_max", "kind": "number", "required": False},
    ],
    "aggregate.bin_stats": [
        {"name": "auto_range", "kind": "boolean", "required": False, "default": False},
        {"name": "x_min", "kind": "number", "required": False},
        {"name": "x_max", "kind": "number", "required": False},
        {"name": "bin_count", "kind": "integer", "required": True},
    ],
    "aggregate.bin_ratio_stats": [
        {"name": "auto_range", "kind": "boolean", "required": False, "default": False},
        {"name": "x_min", "kind": "number", "required": False},
        {"name": "x_max", "kind": "number", "required": False},
        {"name": "bin_count", "kind": "integer", "required": True},
    ],
    "hist.divide": [
        {
            "name": "require_equal_counts",
            "kind": "boolean",
            "required": False,
            "default": False,
        },
        {
            "name": "align_auto_bins",
            "kind": "boolean",
            "required": False,
            "default": False,
        },
    ],
    "aggregate.bin2d_stats": [
        {
            "name": "x_auto_range",
            "kind": "boolean",
            "required": False,
            "default": False,
        },
        {"name": "x_min", "kind": "number", "required": False},
        {"name": "x_max", "kind": "number", "required": False},
        {"name": "x_bin_count", "kind": "integer", "required": True},
        {
            "name": "y_auto_range",
            "kind": "boolean",
            "required": False,
            "default": False,
        },
        {"name": "y_min", "kind": "number", "required": False},
        {"name": "y_max", "kind": "number", "required": False},
        {"name": "y_bin_count", "kind": "integer", "required": True},
    ],
}


def operator_catalog_payload() -> list[Json]:
    out: list[Json] = []
    for op_id in sorted(OPS.keys()):
        spec = OPS[op_id]
        out.append(
            {
                "op": op_id,
                "inputs": dict(spec.input_types),
                "optional_inputs": dict(spec.optional_input_types),
                "output_type": spec.output_type,
                "stateful": bool(spec.stateful),
                "params": list(OP_PARAM_SCHEMAS.get(op_id, [])),
            }
        )
    return out


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser("experiment_control stream_analysis")
    add_manager_args(p)
    add_process_id_arg(p, default="stream_analysis")
    add_rpc_timeout_arg(p, default_ms=2000)
    add_heartbeat_args(p, default_period_s=1.0)
    p.add_argument("--process-data-endpoint", type=str, default=None)
    p.add_argument("--workspace-store-path", type=str, default=None)
    p.add_argument("--max-payload-points", type=int, default=200_000)
    p.add_argument("--max-events-per-cycle", type=int, default=12)
    p.add_argument("--max-hist-output-hz", type=float, default=20.0)
    p.add_argument("--max-trace-output-hz", type=float, default=10.0)
    p.add_argument("--rcvhwm", type=int, default=20_000)
    return p.parse_args(argv)


def _normalize_id(raw: Any) -> str | None:
    text = str(raw or "").strip()
    return text or None


def _structured_record_to_dict(array: np.ndarray) -> dict[str, Any]:
    dtype = array.dtype
    names = dtype.names or ()
    if not names:
        return {}
    record = np.asarray(array, dtype=dtype).reshape(())
    out: dict[str, Any] = {}
    for name in names:
        try:
            value = record[name].item()
        except Exception:
            value = None
        out[str(name)] = value
    return out


def _normalize_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return bool(default)
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _sanitize_json(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return [_sanitize_json(item) for item in value.tolist()]
    if isinstance(value, np.floating):
        value = float(value)
    elif isinstance(value, np.integer):
        return int(value)
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return None
    if isinstance(value, list):
        return [_sanitize_json(item) for item in value]
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    return value


def _parse_trace_decimator(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    if value in {"stride", "mean", "m4"}:
        return value
    return "minmax"


def _bucket_ranges(n: int, bucket_count: int) -> list[tuple[int, int]]:
    if n <= 0 or bucket_count <= 0:
        return []
    out: list[tuple[int, int]] = []
    for i in range(bucket_count):
        start = (i * n) // bucket_count
        stop = ((i + 1) * n) // bucket_count
        if stop <= start:
            stop = min(n, start + 1)
        out.append((start, stop))
    return out


def _validate_trace_decimate_params(params: Json) -> tuple[str, int]:
    method = _parse_trace_decimator(params.get("method"))
    target_points = _normalize_int(params.get("target_points"))
    if target_points is None or target_points <= 0:
        raise ValueError("trace.decimate requires target_points > 0")
    target_points = max(4, min(200_000, int(target_points)))
    return method, target_points


def _as_channel_matrix(array: np.ndarray) -> np.ndarray:
    arr = np.asarray(array)
    if arr.ndim == 0:
        return arr.reshape(1, 1).astype(np.float64, copy=False)
    if arr.ndim == 1:
        return arr.reshape(1, -1).astype(np.float64, copy=False)
    if arr.ndim == 2:
        rows, cols = int(arr.shape[0]), int(arr.shape[1])
        if rows <= 1 or cols <= 1:
            return arr.reshape(1, -1).astype(np.float64, copy=False)
        if rows <= cols:
            return arr.astype(np.float64, copy=False)
        return arr.T.astype(np.float64, copy=False)
    return arr.reshape(1, -1).astype(np.float64, copy=False)


def _parse_channel_indices(raw: Any) -> list[int] | None:
    if raw is None:
        return None
    items: list[Any]
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        text = str(raw).strip()
        if not text:
            return None
        items = [part for part in re.split(r"[,\s;]+", text) if part]
    out: list[int] = []
    seen: set[int] = set()
    for item in items:
        idx = _normalize_int(item)
        if idx is None or idx < 0:
            continue
        if idx in seen:
            continue
        seen.add(idx)
        out.append(int(idx))
    if not out:
        return None
    return out


def _parse_stream_source_mode(raw: Any) -> str:
    value = str(raw or "").strip().lower()
    if value in {"average", "mean"}:
        return "average"
    if value == "sum":
        return "sum"
    return "single"


def _select_trace(array: np.ndarray, channel_index: int) -> tuple[np.ndarray, int, int]:
    matrix = _as_channel_matrix(array)
    channel_count = max(1, int(matrix.shape[0]))
    idx = max(0, min(int(channel_index), channel_count - 1))
    return matrix[idx, :], channel_count, idx


def _reduce_trace_channels(
    array: np.ndarray,
    *,
    reducer: str,
    channel_indices_raw: Any,
) -> tuple[np.ndarray, int, list[int]]:
    matrix = _as_channel_matrix(array)
    channel_count = max(1, int(matrix.shape[0]))
    requested = _parse_channel_indices(channel_indices_raw)
    if requested is None:
        selected = list(range(channel_count))
    else:
        selected = [idx for idx in requested if 0 <= idx < channel_count]
        if not selected:
            selected = list(range(channel_count))
    subset = matrix[np.asarray(selected, dtype=np.int64), :]
    if reducer == "sum":
        reduced = np.sum(subset, axis=0, dtype=np.float64)
    else:
        reduced = np.mean(subset, axis=0, dtype=np.float64)
    return np.asarray(reduced, dtype=np.float64).reshape(-1), channel_count, selected


# Window bounds in seconds from the first sample of the node's input, and the
# sample index each one stands for at the stream's current sample rate.
_TIME_WINDOW_PARAMS = {
    "start_s": "start_idx",
    "stop_s": "stop_idx",
    "bg_start_s": "bg_start_idx",
    "bg_stop_s": "bg_stop_idx",
}
_SAMPLE_PERIOD_PARAM = "sample_period_s"
_TIME_PARAM_OPS = {
    "trace.crop",
    "trace.window_mean",
    "trace.subtract_background",
    "trace.integrate",
}


def _uses_sample_period(params: Json) -> bool:
    return _SAMPLE_PERIOD_PARAM in params or not _TIME_WINDOW_PARAMS.keys().isdisjoint(
        params
    )


def _axis_sample_period_s(axis: ResolvedStreamAxis) -> float | None:
    """Seconds per sample, or None while the stream's time axis is unknown."""
    if axis.source in {"identity", "unresolved"} or axis.units != "s":
        return None
    return axis.increment if axis.increment > 0 else None


def _time_windows_to_indices(params: Json, period_s: float) -> Json:
    out = dict(params)
    for time_key, index_key in _TIME_WINDOW_PARAMS.items():
        if time_key in out:
            out[index_key] = math.floor(float(out.pop(time_key)) / period_s + 0.5)
    return out


def _validate_time_params(node: NodeSpec) -> None:
    present = [key for key in _TIME_WINDOW_PARAMS if key in node.params]
    for key in present:
        value = _normalize_float(node.params[key])
        if value is None or value < 0:
            raise ValueError(f"node {node.node_id!r} {key} must be a number >= 0")
    if present and any(key in node.params for key in _TIME_WINDOW_PARAMS.values()):
        raise ValueError(
            f"node {node.node_id!r} mixes window bounds in seconds and in samples"
        )
    if _SAMPLE_PERIOD_PARAM in node.params:
        period = _normalize_float(node.params[_SAMPLE_PERIOD_PARAM])
        if period is None or period <= 0:
            raise ValueError(f"node {node.node_id!r} sample_period_s must be > 0")


def _validate_time_params_input(node: NodeSpec, nodes: dict[str, NodeSpec]) -> None:
    """Seconds need the stream's own sample spacing, which decimating changes."""
    pending = list(node.inputs.values())
    seen: set[str] = set()
    while pending:
        source = nodes.get(pending.pop())
        if source is None or source.node_id in seen:
            continue
        seen.add(source.node_id)
        if source.op == "trace.decimate":
            raise ValueError(
                f"node {node.node_id!r} uses seconds after {source.node_id!r} "
                "(trace.decimate), which changes the sample spacing"
            )
        pending.extend(source.inputs.values())


def execute_trace_crop(trace_raw: Any, params: Json) -> np.ndarray | None:
    trace = _coerce_trace(trace_raw)
    if trace is None:
        return None
    n = int(trace.size)
    start = _normalize_int(params.get("start_idx"))
    stop = _normalize_int(params.get("stop_idx"))
    if start is None:
        start = 0
    if stop is None:
        stop = n
    start = max(0, min(start, n))
    stop = max(0, min(stop, n))
    if stop <= start:
        return np.asarray([], dtype=np.float64)
    return trace[start:stop]


def execute_trace_gate(trace_raw: Any, *, gate_open: bool) -> np.ndarray | None:
    """Pass a trace through only while an upstream gate scalar is open.

    A closed gate yields `None`, which the publish layer treats as "no value
    this shot" rather than a zeroed/blank trace — so a gated output simply
    goes quiet for rejected shots instead of publishing a misleading frame.
    `gate_open` is the already-resolved gate state (see
    `_workspace_node_gate_open`), which also covers the omitted-gate case.
    """
    trace = _coerce_trace(trace_raw)
    if trace is None:
        return None
    if not gate_open:
        return None
    return trace


def _validate_trace_window_mean_params(params: Json) -> tuple[int, int]:
    start = _normalize_int(params.get("start_idx"))
    stop = _normalize_int(params.get("stop_idx"))
    if start is None or stop is None:
        raise ValueError("trace.window_mean requires start_idx and stop_idx")
    if start < 0 or stop <= start:
        raise ValueError("trace.window_mean requires 0 <= start_idx < stop_idx")
    return int(start), int(stop)


def execute_trace_window_mean(trace_raw: Any, params: Json) -> float | None:
    trace = _coerce_trace(trace_raw)
    if trace is None:
        return None
    start, stop = _validate_trace_window_mean_params(params)
    n = int(trace.size)
    start = min(start, n)
    stop = min(stop, n)
    if stop <= start:
        return None
    window = trace[start:stop]
    finite = window[np.isfinite(window)]
    if finite.size <= 0:
        return None
    return float(np.mean(finite, dtype=np.float64))


def execute_trace_scale(trace_raw: Any, params: Json) -> np.ndarray | None:
    """Multiply a trace by a literal `factor` (default 1.0).

    `factor: -1.0` negates a trace — used as a per-channel polarity step so
    negative-going detector traces can be flipped to a positive-going convention
    (the op set has no other constant/negate primitive).
    """
    trace = _coerce_trace(trace_raw)
    if trace is None:
        return None
    factor = _normalize_float(params.get("factor"))
    if factor is None:
        factor = 1.0
    return trace * factor


def execute_trace_subtract_background(
    trace_raw: Any, params: Json
) -> np.ndarray | None:
    trace = _coerce_trace(trace_raw)
    if trace is None:
        return None
    bg_start = _normalize_int(params.get("bg_start_idx"))
    bg_stop = _normalize_int(params.get("bg_stop_idx"))
    n = int(trace.size)
    if bg_start is None or bg_stop is None:
        return trace
    bg_start = max(0, min(bg_start, n))
    bg_stop = max(0, min(bg_stop, n))
    if bg_stop <= bg_start:
        return trace
    window = trace[bg_start:bg_stop]
    if window.size <= 0:
        return trace
    finite = window[np.isfinite(window)]
    if finite.size <= 0:
        return None
    bg = float(np.mean(finite, dtype=np.float64))
    return trace - bg


def execute_trace_integrate(trace_raw: Any, *, scale: float = 1.0) -> float | None:
    """Sum of the samples, times `scale`.

    With the param `sample_period_s`, `scale` is the actual sample period over
    that one: the result is the sum a trace sampled at `sample_period_s` would
    give, so thresholds on it hold at any sample rate.
    """
    trace = _coerce_trace(trace_raw)
    if trace is None:
        return None
    return float(np.sum(trace, dtype=np.float64)) * scale


def _execute_trace_window_op(
    node: NodeSpec, trace: Any, axis: ResolvedStreamAxis
) -> np.ndarray | float | None:
    """The ops that can take seconds. While the sample period is unknown those
    give no result, rather than one from the wrong part of the trace."""
    params = node.params
    scale = 1.0
    if _uses_sample_period(params):
        period_s = _axis_sample_period_s(axis)
        if period_s is None:
            return None
        params = _time_windows_to_indices(params, period_s)
        scale = period_s / float(params.get(_SAMPLE_PERIOD_PARAM, period_s))
    if node.op == "trace.crop":
        return execute_trace_crop(trace, params)
    if node.op == "trace.window_mean":
        return execute_trace_window_mean(trace, params)
    if node.op == "trace.subtract_background":
        return execute_trace_subtract_background(trace, params)
    return execute_trace_integrate(trace, scale=scale)


def _decimate_trace_stride(points: np.ndarray, *, target_points: int) -> np.ndarray:
    n = int(points.size)
    step = max(1, int(math.ceil(float(n) / float(target_points))))
    out = points[::step]
    if out.size > 0 and float(out[-1]) != float(points[-1]):
        out = np.concatenate([out, points[-1:]])
    return out[:target_points]


def _decimate_trace_mean(points: np.ndarray, *, target_points: int) -> np.ndarray:
    n = int(points.size)
    bucket_count = max(1, min(target_points, n))
    out = np.zeros(bucket_count, dtype=np.float64)
    out_count = 0
    for start, stop in _bucket_ranges(n, bucket_count):
        chunk = points[start:stop]
        if chunk.size <= 0:
            continue
        out[out_count] = float(np.mean(chunk, dtype=np.float64))
        out_count += 1
    return out[:out_count]


def _decimate_trace_m4(points: np.ndarray, *, target_points: int) -> np.ndarray:
    n = int(points.size)
    bucket_count = max(1, min(max(1, target_points // 4), n))
    out = np.zeros(target_points, dtype=np.float64)
    out_count = 0
    for start, stop in _bucket_ranges(n, bucket_count):
        if stop <= start:
            continue
        first_i = start
        last_i = stop - 1
        min_i = start
        max_i = start
        min_v = float(points[start])
        max_v = float(points[start])
        for idx in range(start + 1, stop):
            value = float(points[idx])
            if value < min_v:
                min_v = value
                min_i = idx
            if value > max_v:
                max_v = value
                max_i = idx
        for idx in sorted({first_i, min_i, max_i, last_i}):
            out[out_count] = float(points[idx])
            out_count += 1
            if out_count >= target_points:
                return out[:out_count]
    return out[:out_count]


def _decimate_trace_minmax(points: np.ndarray, *, target_points: int) -> np.ndarray:
    n = int(points.size)
    bucket_count = max(1, min(max(1, target_points // 2), n))
    out = np.zeros(target_points, dtype=np.float64)
    out_count = 0
    for start, stop in _bucket_ranges(n, bucket_count):
        if stop <= start:
            continue
        min_i = start
        max_i = start
        min_v = float(points[start])
        max_v = float(points[start])
        for idx in range(start + 1, stop):
            value = float(points[idx])
            if value < min_v:
                min_v = value
                min_i = idx
            if value > max_v:
                max_v = value
                max_i = idx
        if min_i <= max_i:
            out[out_count] = float(points[min_i])
            out_count += 1
            if max_i != min_i and out_count < target_points:
                out[out_count] = float(points[max_i])
                out_count += 1
        else:
            out[out_count] = float(points[max_i])
            out_count += 1
            if max_i != min_i and out_count < target_points:
                out[out_count] = float(points[min_i])
                out_count += 1
        if out_count >= target_points:
            return out[:out_count]
    return out[:out_count]


def _decimate_trace(
    points: np.ndarray, *, method: str, target_points: int
) -> np.ndarray:
    if method == "stride":
        return _decimate_trace_stride(points, target_points=target_points)
    if method == "mean":
        return _decimate_trace_mean(points, target_points=target_points)
    if method == "m4":
        return _decimate_trace_m4(points, target_points=target_points)
    return _decimate_trace_minmax(points, target_points=target_points)


def execute_trace_decimate(trace_raw: Any, params: Json) -> np.ndarray | None:
    trace = _coerce_trace(trace_raw)
    if trace is None:
        return None
    method, target_points = _validate_trace_decimate_params(params)
    n = int(trace.size)
    if n <= 0 or n <= target_points:
        return trace
    points = trace.astype(np.float64, copy=False)
    return _decimate_trace(points, method=method, target_points=target_points)


def execute_trace_divide(a_raw: Any, b_raw: Any) -> np.ndarray | None:
    a = _coerce_trace(a_raw)
    b = _coerce_trace(b_raw)
    if a is None or b is None:
        return None
    if int(a.size) != int(b.size):
        return None
    # Invalid/zero denominator samples must remain invalid. Filling them with
    # zero can turn a missing normalization sample into a real physical signal
    # downstream (for example, zero transmission -> apparent 100% absorption).
    out = np.full_like(a, np.nan, dtype=np.float64)
    mask = np.isfinite(a) & np.isfinite(b) & (b != 0.0)
    out[mask] = a[mask] / b[mask]
    return out


def execute_trace_scalar_math(
    trace_raw: Any, scalar_raw: Any, *, op: str
) -> np.ndarray | None:
    trace = _coerce_trace(trace_raw)
    scalar = _normalize_float(scalar_raw)
    if trace is None or scalar is None:
        return None
    if op == "add":
        return trace + float(scalar)
    if op == "subtract":
        return trace - float(scalar)
    if op == "multiply":
        return trace * float(scalar)
    if op == "divide":
        if scalar == 0.0:
            return None
        return trace / float(scalar)
    return None


def execute_scalar_binary(a_raw: Any, b_raw: Any, *, op: str) -> float | None:
    a = _normalize_float(a_raw)
    b = _normalize_float(b_raw)
    if a is None or b is None:
        return None
    if op == "add":
        return float(a + b)
    if op == "subtract":
        return float(a - b)
    if op == "multiply":
        return float(a * b)
    if op == "divide":
        if b == 0.0:
            return None
        return float(a / b)
    return None


def _hist_float_list(raw: Any, key: str) -> list[float | None] | None:
    if not isinstance(raw, dict):
        return None
    values = raw.get(key)
    if not isinstance(values, list):
        return None
    return [_normalize_float(value) for value in values]


def _hist_count_list(raw: Any) -> list[int] | None:
    if not isinstance(raw, dict):
        return None
    values = raw.get("count")
    if not isinstance(values, list):
        return None
    out: list[int] = []
    for value in values:
        parsed = _normalize_int(value)
        if parsed is None or parsed < 0:
            return None
        out.append(int(parsed))
    return out


def _hist_x_bins_match(a: list[float | None], b: list[float | None]) -> bool:
    if len(a) != len(b):
        return False
    return all(
        x_a is not None
        and x_b is not None
        and math.isclose(x_a, x_b, rel_tol=1e-12, abs_tol=1e-12)
        for x_a, x_b in zip(a, b, strict=True)
    )


def _hist_union_x_bins(
    a: list[float | None], b: list[float | None]
) -> list[float] | None:
    if any(value is None for value in (*a, *b)):
        return None
    merged = sorted(float(value) for value in (*a, *b) if value is not None)
    out: list[float] = []
    for value in merged:
        if not out or not math.isclose(value, out[-1], rel_tol=1e-12, abs_tol=1e-12):
            out.append(value)
    return out


def _hist_align_values_to_x_bins(
    source_x: list[float | None],
    source_values: list[Any],
    target_x: list[float],
    *,
    missing: Any,
) -> list[Any] | None:
    if len(source_x) != len(source_values) or any(value is None for value in source_x):
        return None
    out: list[Any] = []
    source_index = 0
    for target in target_x:
        if source_index < len(source_x):
            source = source_x[source_index]
            assert source is not None
            if math.isclose(source, target, rel_tol=1e-12, abs_tol=1e-12):
                out.append(source_values[source_index])
                source_index += 1
                continue
        out.append(missing)
    return out if source_index == len(source_x) else None


def _hist_ratio_bin_valid(
    numerator: float | None,
    denominator: float | None,
    source_count: int,
    *,
    count_mismatch: bool,
    require_equal_counts: bool,
) -> bool:
    return bool(
        numerator is not None
        and denominator is not None
        and denominator != 0.0
        and source_count > 0
        and (not require_equal_counts or not count_mismatch)
    )


def _hist_ratio_propagated_uncertainty(
    numerator: float | None,
    denominator: float | None,
    sigma_numerator: float | None,
    sigma_denominator: float | None,
    *,
    valid_ratio: bool,
) -> float:
    if (
        not valid_ratio
        or numerator is None
        or denominator is None
        or denominator == 0.0
        or sigma_numerator is None
        or sigma_denominator is None
    ):
        return math.nan
    return math.sqrt(
        (sigma_numerator / denominator) ** 2
        + ((numerator * sigma_denominator) / (denominator * denominator)) ** 2
    )


def execute_hist_divide(
    numerator_raw: Any, denominator_raw: Any, params: Json | None = None
) -> Json | None:
    # Divide compatible 1D histogram aggregates by their bin means. Source
    # counts may differ and are preserved unless strict count matching is
    # requested. std/sem propagation assumes independent numerator and
    # denominator inputs.
    #
    # Two auto-range histograms with different bins (e.g. one scan split by
    # a shot condition, where one half has a scan point the other has not)
    # are aligned on the union of their bins when strict counts or
    # align_auto_bins is requested; a bin present on one side only is left
    # unpopulated. Otherwise mismatched bins give no result.
    if not isinstance(numerator_raw, dict) or not isinstance(denominator_raw, dict):
        return None
    require_equal_counts = _normalize_bool(
        (params or {}).get("require_equal_counts"), default=False
    )
    align_auto_bins = require_equal_counts or _normalize_bool(
        (params or {}).get("align_auto_bins"), default=False
    )

    num_x = _hist_float_list(numerator_raw, "x_bins")
    den_x = _hist_float_list(denominator_raw, "x_bins")
    num_mean = _hist_float_list(numerator_raw, "mean")
    den_mean = _hist_float_list(denominator_raw, "mean")
    num_std = _hist_float_list(numerator_raw, "std")
    den_std = _hist_float_list(denominator_raw, "std")
    num_sem = _hist_float_list(numerator_raw, "sem")
    den_sem = _hist_float_list(denominator_raw, "sem")
    num_count = _hist_count_list(numerator_raw)
    den_count = _hist_count_list(denominator_raw)

    arrays = (
        num_x,
        den_x,
        num_mean,
        den_mean,
        num_std,
        den_std,
        num_sem,
        den_sem,
        num_count,
        den_count,
    )
    if any(values is None for values in arrays):
        return None

    assert num_x is not None and den_x is not None
    assert num_mean is not None and den_mean is not None
    assert num_std is not None and den_std is not None
    assert num_sem is not None and den_sem is not None
    assert num_count is not None and den_count is not None

    num_size = len(num_x)
    den_size = len(den_x)
    if any(
        len(values) != expected_size
        for expected_size, series_group in (
            (num_size, (num_mean, num_std, num_sem, num_count)),
            (den_size, (den_mean, den_std, den_sem, den_count)),
        )
        for values in series_group
    ):
        return None

    aligned_auto_bins = False
    if not _hist_x_bins_match(num_x, den_x):
        both_auto_range = bool(
            numerator_raw.get("auto_range", False)
            and denominator_raw.get("auto_range", False)
        )
        if not align_auto_bins or not both_auto_range:
            return None
        union_x = _hist_union_x_bins(num_x, den_x)
        max_bins = min(
            _normalize_int(numerator_raw.get("max_bin_count")) or len(union_x or []),
            _normalize_int(denominator_raw.get("max_bin_count")) or len(union_x or []),
        )
        if union_x is None or len(union_x) > max_bins:
            return None
        aligned = (
            _hist_align_values_to_x_bins(num_x, num_mean, union_x, missing=None),
            _hist_align_values_to_x_bins(den_x, den_mean, union_x, missing=None),
            _hist_align_values_to_x_bins(num_x, num_std, union_x, missing=None),
            _hist_align_values_to_x_bins(den_x, den_std, union_x, missing=None),
            _hist_align_values_to_x_bins(num_x, num_sem, union_x, missing=None),
            _hist_align_values_to_x_bins(den_x, den_sem, union_x, missing=None),
            _hist_align_values_to_x_bins(num_x, num_count, union_x, missing=0),
            _hist_align_values_to_x_bins(den_x, den_count, union_x, missing=0),
        )
        if any(values is None for values in aligned):
            return None
        (
            num_mean,
            den_mean,
            num_std,
            den_std,
            num_sem,
            den_sem,
            num_count,
            den_count,
        ) = aligned
        num_mean = list(num_mean)  # type: ignore[arg-type]
        den_mean = list(den_mean)  # type: ignore[arg-type]
        num_std = list(num_std)  # type: ignore[arg-type]
        den_std = list(den_std)  # type: ignore[arg-type]
        num_sem = list(num_sem)  # type: ignore[arg-type]
        den_sem = list(den_sem)  # type: ignore[arg-type]
        num_count = list(num_count)  # type: ignore[arg-type]
        den_count = list(den_count)  # type: ignore[arg-type]
        num_x = list(union_x)
        den_x = list(union_x)
        aligned_auto_bins = True

    # Both matching paths above reject missing x values; cast records that
    # invariant for static checking without adding another runtime branch.
    x_bins = cast(list[float], num_x)
    size = len(x_bins)
    ratio_mean: list[float] = []
    ratio_std: list[float] = []
    ratio_sem: list[float] = []
    counts: list[int] = []
    count_mismatch_bin_count = 0

    for index in range(size):
        numerator = num_mean[index]
        denominator = den_mean[index]
        source_count = min(num_count[index], den_count[index])
        count_mismatch = num_count[index] != den_count[index]
        count_mismatch_bin_count += int(count_mismatch)
        valid_ratio = _hist_ratio_bin_valid(
            numerator,
            denominator,
            source_count,
            count_mismatch=count_mismatch,
            require_equal_counts=require_equal_counts,
        )
        if valid_ratio:
            assert numerator is not None and denominator is not None
            ratio_mean.append(float(numerator / denominator))
            counts.append(source_count)
        else:
            ratio_mean.append(math.nan)
            counts.append(0)
        ratio_std.append(
            _hist_ratio_propagated_uncertainty(
                numerator,
                denominator,
                num_std[index],
                den_std[index],
                valid_ratio=valid_ratio,
            )
        )
        ratio_sem.append(
            _hist_ratio_propagated_uncertainty(
                numerator,
                denominator,
                num_sem[index],
                den_sem[index],
                valid_ratio=valid_ratio,
            )
        )

    out: Json = {
        "auto_range": bool(
            numerator_raw.get("auto_range", False)
            and denominator_raw.get("auto_range", False)
        ),
        "x_min": (
            x_bins[0]
            if aligned_auto_bins and x_bins
            else numerator_raw.get("x_min")
        ),
        "x_max": (
            x_bins[-1]
            if aligned_auto_bins and x_bins
            else numerator_raw.get("x_max")
        ),
        "bin_count": int(
            min(
                _normalize_int(numerator_raw.get("bin_count")) or size,
                _normalize_int(denominator_raw.get("bin_count")) or size,
            )
        ),
        "active_bin_count": int(size),
        "max_bin_count": int(
            min(
                _normalize_int(numerator_raw.get("max_bin_count")) or size,
                _normalize_int(denominator_raw.get("max_bin_count")) or size,
            )
        ),
        "populated_bin_count": int(
            sum(
                1
                for count, value in zip(counts, ratio_mean, strict=True)
                if count > 0 and math.isfinite(value)
            )
        ),
        "x_bins": x_bins,
        "count": counts,
        "numerator_count": num_count,
        "denominator_count": den_count,
        "require_equal_counts": bool(require_equal_counts),
        "count_mismatch_bin_count": int(count_mismatch_bin_count),
        "mean": ratio_mean,
        "std": ratio_std,
        "sem": ratio_sem,
        "dropped_samples": 0,
        "numerator_dropped_samples": int(
            _normalize_int(numerator_raw.get("dropped_samples")) or 0
        ),
        "denominator_dropped_samples": int(
            _normalize_int(denominator_raw.get("dropped_samples")) or 0
        ),
        "uncertainty_assumption": "independent_inputs",
    }
    return _sanitize_json(out)


def _parse_threshold_mode(raw: Any) -> str:
    mode = str(raw if raw is not None else "gt").strip().lower()
    aliases = {
        ">": "gt",
        "gt": "gt",
        ">=": "gte",
        "ge": "gte",
        "gte": "gte",
        "<": "lt",
        "lt": "lt",
        "<=": "lte",
        "le": "lte",
        "lte": "lte",
    }
    normalized = aliases.get(mode)
    if normalized is None:
        raise ValueError(
            "scalar.threshold mode must be one of gt, gte, lt, lte, >, >=, <, <="
        )
    return normalized


def _validate_scalar_threshold_params(params: Json) -> tuple[float, str]:
    threshold = _normalize_float(params.get("threshold"))
    if threshold is None:
        raise ValueError("scalar.threshold requires numeric threshold")
    mode = _parse_threshold_mode(params.get("mode", "gt"))
    return float(threshold), mode


def execute_scalar_threshold(
    x_raw: Any,
    *,
    threshold: float,
    mode: str,
) -> float | None:
    x = _normalize_float(x_raw)
    if x is None:
        return None
    if mode == "gt":
        passed = x > threshold
    elif mode == "gte":
        passed = x >= threshold
    elif mode == "lt":
        passed = x < threshold
    elif mode == "lte":
        passed = x <= threshold
    else:
        return None
    return 1.0 if passed else 0.0


def _workspace_node_gate_open(node: NodeSpec, values: dict[str, Any]) -> bool:
    """Return whether an optional node gate is open.

    An omitted gate means unconditional execution. Once a gate input is wired,
    however, a missing/invalid upstream value must fail closed rather than being
    confused with an omitted gate.
    """
    gate_source = node.inputs.get("gate")
    if gate_source is None:
        return True
    return _gate_open(values.get(gate_source), default=False)


def _node_signature(op: str) -> OpSpec:
    if op not in OPS:
        raise ValueError(f"unknown operator {op!r}")
    return OPS[op]


def _is_special_input_source(op: str, port: str, source_id: str) -> bool:
    return (
        op == "fit.curve_1d"
        and port == "x"
        and str(source_id).strip() == SAMPLE_INDEX_INPUT_TOKEN
    )


def _normalize_node(raw: Any, *, index: int) -> NodeSpec:
    if not isinstance(raw, dict):
        raise ValueError(f"graph.nodes[{index}] must be an object")
    node_id = _normalize_id(raw.get("node_id"))
    if node_id is None:
        raise ValueError(f"graph.nodes[{index}].node_id is required")
    op = _normalize_id(raw.get("op"))
    if op is None:
        raise ValueError(f"graph.nodes[{index}].op is required")
    params = _normalize_node_params(raw.get("params"), index=index)
    inputs = _normalize_node_inputs(raw.get("inputs"), index=index)
    op = _normalize_node_legacy_op(op=op, params=params)

    return NodeSpec(node_id=node_id, op=op, params=params, inputs=inputs)


def _normalize_node_params(params_raw: Any, *, index: int) -> Json:
    if params_raw is None:
        return {}
    if isinstance(params_raw, dict):
        return dict(params_raw)
    raise ValueError(f"graph.nodes[{index}].params must be an object")


def _normalize_node_inputs(inputs_raw: Any, *, index: int) -> dict[str, str]:
    if inputs_raw is None:
        return {}
    if not isinstance(inputs_raw, dict):
        raise ValueError(f"graph.nodes[{index}].inputs must be an object")
    inputs: dict[str, str] = {}
    for key, value in inputs_raw.items():
        port = _normalize_id(key)
        source = _normalize_id(value)
        if port is None or source is None:
            raise ValueError(f"graph.nodes[{index}].inputs entries must be strings")
        inputs[port] = source
    return inputs


def _normalize_node_legacy_op(*, op: str, params: Json) -> str:
    # Legacy migration: old dedicated stream reducer ops are folded into source.stream.
    if op == "source.stream_average":
        params.setdefault("channel_mode", "average")
        return "source.stream"
    if op == "source.stream_sum":
        params.setdefault("channel_mode", "sum")
        return "source.stream"
    return op


def _parse_workspace_root(
    config: Json,
) -> tuple[str, bool, list[NodeSpec], dict[str, NodeSpec]]:
    workspace_id = _normalize_id(config.get("workspace_id"))
    if workspace_id is None:
        raise ValueError("workspace_id is required")
    enabled = bool(config.get("enabled", True))

    graph_raw = config.get("graph")
    if not isinstance(graph_raw, dict):
        raise ValueError("graph is required and must be an object")
    nodes_raw = graph_raw.get("nodes")
    if not isinstance(nodes_raw, list) or not nodes_raw:
        raise ValueError("graph.nodes must be a non-empty list")

    nodes_list = [_normalize_node(raw, index=i) for i, raw in enumerate(nodes_raw)]
    nodes: dict[str, NodeSpec] = {}
    for node in nodes_list:
        if node.node_id in nodes:
            raise ValueError(f"duplicate node id {node.node_id!r}")
        nodes[node.node_id] = node
    return workspace_id, enabled, nodes_list, nodes


def _compile_workspace_dependencies(
    *, nodes_list: list[NodeSpec], nodes: dict[str, NodeSpec]
) -> dict[str, set[str]]:
    deps: dict[str, set[str]] = {}
    for node in nodes_list:
        dependencies: set[str] = set()
        for port, source_id in node.inputs.items():
            if _is_special_input_source(node.op, port, source_id):
                continue
            dependencies.add(source_id)
        missing = [dep for dep in dependencies if dep not in nodes]
        if missing:
            raise ValueError(
                f"node {node.node_id!r} references unknown inputs {missing}"
            )
        deps[node.node_id] = dependencies
    return deps


def _compile_workspace_order(deps: dict[str, set[str]]) -> list[str]:
    try:
        sorter = TopologicalSorter(deps)
        return list(sorter.static_order())
    except Exception as exc:
        raise ValueError(f"graph is cyclic: {exc}") from exc


def _validate_compiled_node(
    *,
    node: NodeSpec,
    out_type: dict[str, str],
    source_stream_nodes: list[str],
) -> None:
    sig = _node_signature(node.op)
    _validate_node_input_contract(node=node, sig=sig, out_type=out_type)
    if node.op in _TIME_PARAM_OPS:
        _validate_time_params(node)
    _validate_node_op_params(node=node, source_stream_nodes=source_stream_nodes)
    out_type[node.node_id] = sig.output_type


def _validate_node_input_contract(
    *,
    node: NodeSpec,
    sig: OpSpec,
    out_type: dict[str, str],
) -> None:
    required_inputs = set(sig.input_types.keys())
    optional_inputs = set(sig.optional_input_types.keys())
    expected_inputs = required_inputs | optional_inputs
    given_inputs = set(node.inputs.keys())
    missing_inputs = sorted(required_inputs - given_inputs)
    unknown_inputs = sorted(given_inputs - expected_inputs)
    if missing_inputs or unknown_inputs:
        raise ValueError(
            f"node {node.node_id!r} inputs mismatch; "
            f"missing required {missing_inputs}, unknown {unknown_inputs}, "
            f"allowed {sorted(expected_inputs)}"
        )
    for port, source_id in node.inputs.items():
        _validate_node_input_type(
            node=node,
            sig=sig,
            out_type=out_type,
            port=port,
            source_id=source_id,
        )


def _validate_node_input_type(
    *,
    node: NodeSpec,
    sig: OpSpec,
    out_type: dict[str, str],
    port: str,
    source_id: str,
) -> None:
    if _is_special_input_source(node.op, port, source_id):
        return
    expected_type = sig.input_types.get(port) or sig.optional_input_types.get(port)
    if expected_type is None:
        raise ValueError(f"node {node.node_id!r} has unknown input port {port!r}")
    source_type = out_type.get(source_id)
    if source_type != expected_type:
        raise ValueError(
            f"node {node.node_id!r} input {port!r} expects {expected_type}, "
            f"got {source_type} from {source_id!r}"
        )


def _validate_node_op_params(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    validator = _NODE_OP_PARAM_VALIDATORS.get(node.op)
    if validator is None:
        return
    validator(node=node, source_stream_nodes=source_stream_nodes)


def _validate_source_stream_node(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    source_stream_nodes.append(node.node_id)
    did = _normalize_id(node.params.get("device_id"))
    stream = _normalize_id(node.params.get("stream"))
    if did is None or stream is None:
        raise ValueError(
            f"node {node.node_id!r} {node.op} requires device_id and stream"
        )
    _ = _parse_stream_source_mode(node.params.get("channel_mode"))
    _ = _parse_channel_indices(node.params.get("channel_indices"))


def _validate_source_records_node(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    source_stream_nodes.append(node.node_id)
    did = _normalize_id(node.params.get("device_id"))
    stream = _normalize_id(node.params.get("stream"))
    if did is None or stream is None:
        raise ValueError(
            f"node {node.node_id!r} {node.op} requires device_id and stream"
        )


def _validate_source_context_field_node(node: NodeSpec) -> None:
    field = _normalize_id(node.params.get("field"))
    if field is None:
        raise ValueError(f"node {node.node_id!r} source.context_field requires field")


def _validate_source_telemetry_nearest_node(node: NodeSpec) -> None:
    did = _normalize_id(node.params.get("device_id"))
    signal = _normalize_id(node.params.get("signal"))
    if did is None or signal is None:
        raise ValueError(
            f"node {node.node_id!r} source.telemetry_nearest requires device_id and signal"
        )
    max_dt_s = _normalize_float(node.params.get("max_dt_s", 2.0))
    if max_dt_s is None or max_dt_s <= 0:
        raise ValueError(
            f"node {node.node_id!r} source.telemetry_nearest requires max_dt_s > 0"
        )


def _validate_node_scalar_threshold(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = _validate_scalar_threshold_params(node.params)


def _validate_node_trace_rolling_mean(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = TraceRollingMeanState.from_params(node.params)


def _validate_node_trace_block_average(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = TraceBlockAverageState.from_params(node.params)


def _validate_node_trace_decimate(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = _validate_trace_decimate_params(node.params)


def _validate_node_trace_window_mean(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    if "start_s" in node.params or "stop_s" in node.params:
        # Any sample period orders the two bounds the same way.
        _ = _validate_trace_window_mean_params(
            _time_windows_to_indices(node.params, 1e-12)
        )
        return
    _ = _validate_trace_window_mean_params(node.params)


def _validate_node_fit_curve_1d(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = _validate_fit_curve_params(node.params)


def _validate_node_fit_from_hist(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = _validate_fit_from_hist_params(node.params)


def _validate_node_fit_param(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = _normalize_fit_param_name(node.params.get("name", "center"))


def _validate_node_aggregate_bin_stats(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = BinStatsState.from_params(node.params)


def _validate_node_aggregate_bin_ratio_stats(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = BinRatioStatsState.from_params(node.params)


def _validate_node_aggregate_bin2d_stats(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _ = Bin2DStatsState.from_params(node.params)


def _validate_node_source_context_field(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _validate_source_context_field_node(node)


def _validate_node_source_telemetry_nearest(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    _validate_source_telemetry_nearest_node(node)


def _validate_node_record_field(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    field = _normalize_id(node.params.get("field"))
    if field is None:
        raise ValueError(f"node {node.node_id!r} {node.op} requires field")


def _validate_node_record_filter_eq(
    *,
    node: NodeSpec,
    source_stream_nodes: list[str],
) -> None:
    del source_stream_nodes
    field = _normalize_id(node.params.get("field"))
    if field is None:
        raise ValueError(f"node {node.node_id!r} {node.op} requires field")


# All validators take node + source_stream_nodes as keyword-only args.
# The Protocol below documents the exact signature so the dict's value
# type matches what's actually invoked at the call site (kwargs).
class _NodeValidator(Protocol):
    def __call__(self, *, node: NodeSpec, source_stream_nodes: list[str]) -> None: ...


_NODE_OP_PARAM_VALIDATORS: dict[str, _NodeValidator] = {
    "source.stream": _validate_source_stream_node,
    "source.records": _validate_source_records_node,
    "source.context_field": _validate_node_source_context_field,
    "source.telemetry_nearest": _validate_node_source_telemetry_nearest,
    "scalar.threshold": _validate_node_scalar_threshold,
    "record.field": _validate_node_record_field,
    "record.filter_eq": _validate_node_record_filter_eq,
    "trace.rolling_mean": _validate_node_trace_rolling_mean,
    "trace.block_average": _validate_node_trace_block_average,
    "trace.decimate": _validate_node_trace_decimate,
    "trace.window_mean": _validate_node_trace_window_mean,
    "fit.curve_1d": _validate_node_fit_curve_1d,
    "fit.from_hist_agg": _validate_node_fit_from_hist,
    "fit.param": _validate_node_fit_param,
    "aggregate.bin_stats": _validate_node_aggregate_bin_stats,
    "aggregate.bin_ratio_stats": _validate_node_aggregate_bin_ratio_stats,
    "aggregate.bin2d_stats": _validate_node_aggregate_bin2d_stats,
}


def _compile_workspace_outputs(
    *,
    config: Json,
    nodes: dict[str, NodeSpec],
    out_type: dict[str, str],
) -> list[PublishOutput]:
    outputs_raw = _compile_workspace_outputs_raw(config)
    outputs: list[PublishOutput] = []
    output_ids: set[str] = set()
    for idx, item in enumerate(outputs_raw):
        output = _compile_workspace_output_item(
            item=item,
            idx=idx,
            nodes=nodes,
            out_type=out_type,
            seen_output_ids=output_ids,
        )
        outputs.append(output)
    return outputs


def _compile_workspace_outputs_raw(config: Json) -> list[Any]:
    publish_raw = config.get("publish")
    publish = publish_raw if isinstance(publish_raw, dict) else {}
    outputs_raw = publish.get("outputs")
    if outputs_raw is None:
        return []
    if not isinstance(outputs_raw, list):
        raise ValueError("publish.outputs must be a list")
    return outputs_raw


def _compile_workspace_output_item(
    *,
    item: Any,
    idx: int,
    nodes: dict[str, NodeSpec],
    out_type: dict[str, str],
    seen_output_ids: set[str],
) -> PublishOutput:
    if not isinstance(item, dict):
        raise ValueError(f"publish.outputs[{idx}] must be an object")
    output_id = _normalize_id(item.get("output_id"))
    if output_id is None:
        raise ValueError(f"publish.outputs[{idx}].output_id is required")
    if output_id in seen_output_ids:
        raise ValueError(f"duplicate publish output_id {output_id!r}")
    node_id = _normalize_id(item.get("node_id"))
    if node_id is None:
        raise ValueError(f"publish.outputs[{idx}].node_id is required")
    if node_id not in nodes:
        raise ValueError(
            f"publish.outputs[{idx}].node_id references unknown node {node_id!r}"
        )
    kind = out_type.get(node_id)
    if kind is None:
        raise ValueError(
            f"publish.outputs[{idx}].node_id has no output type {node_id!r}"
        )
    if kind not in {"scalar", "hist_agg", "hist2d", "trace", "params_map", "fit_1d"}:
        raise ValueError(
            f"publish.outputs[{idx}].node_id type {kind!r} is not publishable in v1"
        )
    label_raw = item.get("label")
    label = str(label_raw).strip() if isinstance(label_raw, str) else None
    seen_output_ids.add(output_id)
    return PublishOutput(
        output_id=output_id,
        node_id=node_id,
        kind=kind,
        label=label or None,
    )


def _prune_unreachable_nodes(
    *,
    order: list[str],
    deps: dict[str, set[str]],
    outputs: list[PublishOutput],
    source_stream_node_ids: list[str],
) -> list[str]:
    """Return `order` filtered to nodes reachable from any published output.

    Per-event execution walks every node in `order`; a node that no output
    transitively depends on does nothing observable but still pays its
    dispatch + handler cost on every chunk_ready. Pruning is purely a
    compile-time optimization — runtime behaviour is unchanged for any
    workspace whose output set genuinely depends on every node (the common
    case for UI-built workspaces).

    All source stream nodes are always considered reachable so the per-event
    loop keeps reading each subscribed channel selection even when nothing
    downstream consumes it directly.

    Stateful operators (fits, aggregates) are preserved as long as they
    sit on a path to a published output — they need to run on every event
    to keep their internal state coherent.
    """
    reachable: set[str] = set(source_stream_node_ids)
    queue: list[str] = [out.node_id for out in outputs] + list(source_stream_node_ids)
    while queue:
        node_id = queue.pop()
        # `reachable` is a set so `add` is a no-op for already-visited
        # nodes; the `dep not in reachable` guard below keeps us from
        # re-enqueuing them, so the walk still terminates.
        reachable.add(node_id)
        for dep in deps.get(node_id, ()):  # type: ignore[arg-type]
            if dep not in reachable:
                queue.append(dep)
    return [node_id for node_id in order if node_id in reachable]


def compile_workspace_graph(config: Json) -> CompiledWorkspace:
    workspace_id, enabled, nodes_list, nodes = _parse_workspace_root(config)
    deps = _compile_workspace_dependencies(nodes_list=nodes_list, nodes=nodes)
    order = _compile_workspace_order(deps)
    out_type: dict[str, str] = {}
    source_stream_nodes: list[str] = []
    for node_id in order:
        node = nodes[node_id]
        _validate_compiled_node(
            node=node,
            out_type=out_type,
            source_stream_nodes=source_stream_nodes,
        )
        if _uses_sample_period(node.params) and node.op in _TIME_PARAM_OPS:
            _validate_time_params_input(node, nodes)

    if not source_stream_nodes:
        raise ValueError("graph must contain at least one source stream node")
    # Multiple source.stream nodes are allowed (e.g. one channel selection for
    # fluorescence, another for absorption), but they must all read the SAME
    # (device_id, stream) — a workspace subscribes to exactly one stream.
    stream_keys = {
        (
            str(nodes[node_id].params["device_id"]).strip(),
            str(nodes[node_id].params["stream"]).strip(),
        )
        for node_id in source_stream_nodes
    }
    if len(stream_keys) != 1:
        raise ValueError(
            "all source.stream nodes must reference the same device_id/stream"
        )
    stream_key = next(iter(stream_keys))
    outputs = _compile_workspace_outputs(config=config, nodes=nodes, out_type=out_type)

    # Prune nodes that don't feed any published output. Done after
    # outputs are compiled so we have the full set of consumer node_ids
    # to walk backwards from.
    order = _prune_unreachable_nodes(
        order=order,
        deps=deps,
        outputs=outputs,
        source_stream_node_ids=source_stream_nodes,
    )

    return CompiledWorkspace(
        workspace_id=workspace_id,
        enabled=enabled,
        nodes=nodes,
        order=order,
        stream_source_node_ids=source_stream_nodes,
        stream_key=stream_key,
        node_output_types=dict(out_type),
        outputs=outputs,
    )


class StreamAnalysisProcess(ManagedProcessBase):
    def __init__(
        self,
        *,
        manager_rpc: str,
        manager_pub: str,
        process_id: str,
        rpc_timeout_ms: int,
        heartbeat_endpoint: str | None,
        process_data_endpoint: str | None = None,
        heartbeat_period_s: float = 1.0,
        max_payload_points: int = 200_000,
        max_events_per_cycle: int = 12,
        max_hist_output_hz: float = 20.0,
        max_trace_output_hz: float = 10.0,
        rcvhwm: int = 20_000,
        workspace_store_path: str | None = None,
    ) -> None:
        super().__init__(
            process_id=process_id,
            heartbeat_endpoint=heartbeat_endpoint,
            process_data_endpoint=process_data_endpoint,
            heartbeat_period_s=heartbeat_period_s,
        )
        self._manager_helper = ManagerClientHelper(
            manager_rpc=manager_rpc,
            manager_pub=manager_pub,
            rpc_timeout_ms=int(rpc_timeout_ms),
        )
        self._manager = self._manager_helper.init_client(
            ctx=self._ctx,
            process_id=self._process_id,
            subscribe_telemetry=False,
        )
        # Resolved stream axes, keyed by (device_id, stream). Active declared
        # axes are refreshed periodically so digitizer reconfiguration is
        # picked up without a workspace reapply; see also the
        # stream_analysis.stream_axis.refresh RPC.
        self._stream_axis_cache: dict[
            tuple[str, str], tuple[ResolvedStreamAxis, float]
        ] = {}
        self._stream_axis_ttl_s = 60.0
        self._stream_axis_refresh_s = 60.0
        self._stream_axis_next_refresh = 0.0
        self._axis_rpc_timeout_ms = min(int(rpc_timeout_ms), 1500)
        self._sub = self._manager_helper.open_sub(
            ctx=self._ctx,
            topics=("manager.chunk_ready", "manager.telemetry_update"),
            rcvtimeo_ms=200,
        )
        self._sub.setsockopt(zmq.RCVHWM, max(1, int(rcvhwm)))

        self._max_payload_points = max(1, int(max_payload_points))
        self._max_events_per_cycle = max(1, int(max_events_per_cycle))
        max_hist_hz = float(max_hist_output_hz)
        if not math.isfinite(max_hist_hz) or max_hist_hz <= 0:
            self._hist_output_period_s = 0.0
        else:
            self._hist_output_period_s = 1.0 / max_hist_hz
        max_trace_hz = float(max_trace_output_hz)
        if not math.isfinite(max_trace_hz) or max_trace_hz <= 0:
            self._trace_output_period_s = 0.0
        else:
            self._trace_output_period_s = 1.0 / max_trace_hz

        self._workspaces: dict[str, WorkspaceRuntime] = {}
        self._stream_to_workspaces: dict[tuple[str, str], set[str]] = {}
        self._readers: dict[tuple[str, str], ShmRingReader] = {}
        self._last_seq: dict[tuple[str, str], int] = {}
        self._trace_writers: dict[tuple[str, str], ShmRingWriter] = {}
        self._trace_writer_slot_count = 128
        self._stream_context: dict[
            tuple[str, str], tuple[int | None, dict[str, Any] | None]
        ] = {}
        # Per-stream context keyed by stream sequence number. This lets us
        # apply the correct context to each ring event when we process backlog.
        # Per-stream bucket type. OrderedDict gives O(1) "drop oldest"
        # eviction via popitem(last=False); the prior dict + sorted(keys())
        # eviction was O(n log n) per insert past capacity, which dominated
        # CPU on high-frequency streams once the bucket filled.
        self._context_by_seq: dict[
            tuple[str, str],
            "OrderedDict[int, tuple[int | None, dict[str, Any] | None]]",
        ] = {}
        self._context_cache_limit = 8192
        self._telemetry_history: dict[tuple[str, str], list[tuple[float, float]]] = {}
        self._telemetry_history_max_points = 4096
        self._telemetry_history_max_age_s = 300.0
        self._telemetry_history_prune_period_s = 30.0
        self._telemetry_history_last_prune_mono = 0.0
        self._latest_output_payloads: dict[tuple[str, str], Json] = {}

        self._processed_updates = 0
        self._dropped_updates = 0
        self._rpc_registry = self._build_rpc_registry()
        self._hist_last_emit_mono: dict[str, float] = {}
        self._trace_last_emit_mono: dict[str, float] = {}
        self._workspace_store_path = self._normalize_workspace_store_path(
            workspace_store_path
        )
        self._workspace_store_dirty = False
        self._workspace_store_last_loaded_wall_s: float | None = None
        self._workspace_store_last_saved_wall_s: float | None = None
        self._workspace_store_last_error: str | None = None

        self._init_rpc_router()
        self._init_poller(
            include_rpc=True,
            include_sub=False,
            extra=[(self._sub, zmq.POLLIN)],
        )
        self._autoload_workspace_store()
        self._advertise_process_rpc()
        self._start_process_data_pub()
        self._start_heartbeat_thread(state_provider=lambda: "RUNNING")

    @staticmethod
    def _normalize_workspace_store_path(raw: Any) -> Path | None:
        text = str(raw or "").strip()
        if not text:
            return None
        return Path(text).expanduser().resolve()

    @staticmethod
    def _workspace_etag(workspace_id: str, revision: int) -> str:
        return f"{workspace_id}:{int(revision)}"

    @staticmethod
    def _yaml_dump(payload: Any, existing_text: str | None = None) -> str:
        """Serialize the store, keeping the current file's formatting.

        The workspace store is hand-written — comments, blank-line
        grouping, flow-style output lists — and a save from the UI used
        to flatten all of it. `dump_yaml_preserving` patches the file
        that is already there and falls back to a plain dump when it
        cannot.
        """
        return dump_yaml_preserving(payload, existing_text)

    def _workspace_store_status_payload(self) -> Json:
        path = self._workspace_store_path
        exists = bool(path is not None and path.exists())
        return {
            "path": str(path) if path is not None else None,
            "exists": exists,
            "dirty": bool(self._workspace_store_dirty),
            "workspace_count": len(self._workspaces),
            "last_loaded_wall_s": self._workspace_store_last_loaded_wall_s,
            "last_saved_wall_s": self._workspace_store_last_saved_wall_s,
            "last_error": self._workspace_store_last_error,
        }

    def _serialize_workspace_store_payload(self) -> Json:
        workspaces: list[Json] = []
        for workspace_id in sorted(self._workspaces.keys()):
            runtime = self._workspaces[workspace_id]
            raw = dict(runtime.raw_config)
            raw["workspace_id"] = runtime.compiled.workspace_id
            raw["enabled"] = bool(runtime.compiled.enabled)
            if not isinstance(raw.get("graph"), dict):
                raw["graph"] = {}
            if not isinstance(raw.get("publish"), dict):
                raw["publish"] = {}
            workspaces.append(_sanitize_json(raw))
        return {
            "version": 1,
            "workspaces": workspaces,
        }

    @staticmethod
    def _parse_workspace_store_payload(raw: Any) -> list[Json]:
        if raw is None:
            return []
        source_items = StreamAnalysisProcess._workspace_store_source_items(raw)
        entries = [
            StreamAnalysisProcess._workspace_store_normalize_entry(key=key, item=item)
            for key, item in source_items
        ]
        entries.sort(key=lambda item: str(item.get("workspace_id", "")))
        return entries

    @staticmethod
    def _workspace_store_source_items(raw: Any) -> list[tuple[str | None, Any]]:
        if isinstance(raw, list):
            return [(None, item) for item in raw]
        if not isinstance(raw, dict):
            raise ValueError("workspace store payload must be a dict or list")
        if "workspaces" in raw:
            return StreamAnalysisProcess._workspace_store_items_from_workspaces(
                raw.get("workspaces")
            )
        if "workspace_id" in raw and "graph" in raw:
            return [(None, raw)]
        if len(raw) == 0:
            return []
        raise ValueError("workspace store must contain workspaces list or mapping")

    @staticmethod
    def _workspace_store_items_from_workspaces(
        workspaces_raw: Any,
    ) -> list[tuple[str | None, Any]]:
        if workspaces_raw is None:
            return []
        if isinstance(workspaces_raw, list):
            return [(None, item) for item in workspaces_raw]
        if isinstance(workspaces_raw, dict):
            return list(workspaces_raw.items())
        raise ValueError("workspace store workspaces must be list or mapping")

    @staticmethod
    def _workspace_store_normalize_entry(*, key: str | None, item: Any) -> Json:
        if not isinstance(item, dict):
            raise ValueError("workspace entry must be an object")
        cfg = dict(item)
        if _normalize_id(cfg.get("workspace_id")) is None and key is not None:
            cfg["workspace_id"] = str(key).strip()
        workspace_id = _normalize_id(cfg.get("workspace_id"))
        if workspace_id is None:
            raise ValueError("workspace entry missing workspace_id")
        return cfg

    def _clear_workspaces(self, *, mark_dirty: bool, publish: bool) -> list[str]:
        removed = sorted(self._workspaces.keys())
        self._workspaces.clear()
        self._latest_output_payloads.clear()
        for key in list(self._trace_writers.keys()):
            self._drop_trace_writer(key)
        self._trace_writers.clear()
        self._hist_last_emit_mono.clear()
        self._trace_last_emit_mono.clear()
        self._rebuild_stream_index()
        if mark_dirty and self._workspace_store_path is not None:
            self._workspace_store_dirty = True
        if publish:
            self._publish_workspace_status(
                "*",
                status="cleared",
                details={"removed": removed},
            )
        return removed

    def _reload_workspace_store(self, *, strict_missing: bool) -> Json:
        path = self._workspace_store_path
        if path is None:
            raise ValueError("workspace_store_path is not configured")
        try:
            if not path.exists():
                if strict_missing:
                    raise FileNotFoundError(str(path))
                self._workspace_store_last_error = None
                self._workspace_store_last_loaded_wall_s = time.time()
                self._workspace_store_dirty = False
                return {"loaded_workspace_ids": []}
            loaded = load_yaml_file(path)
            configs = self._parse_workspace_store_payload(loaded)
            self._clear_workspaces(mark_dirty=False, publish=False)
            loaded_ids: list[str] = []
            for cfg in configs:
                runtime, _reset = self._put_workspace_from_config(
                    cfg,
                    expected_revision=None,
                    mark_dirty=False,
                    publish=True,
                )
                loaded_ids.append(runtime.compiled.workspace_id)
            self._workspace_store_last_error = None
            self._workspace_store_last_loaded_wall_s = time.time()
            self._workspace_store_dirty = False
            return {"loaded_workspace_ids": loaded_ids}
        except Exception as exc:
            self._workspace_store_last_error = str(exc)
            raise

    def _autoload_workspace_store(self) -> None:
        if self._workspace_store_path is None:
            return
        try:
            self._reload_workspace_store(strict_missing=False)
        except Exception as exc:
            self._workspace_store_last_error = str(exc)
            self._publish_error(
                workspace_id=None,
                code="workspace_store_load_failed",
                message=str(exc),
                details={"path": str(self._workspace_store_path)},
            )

    def _save_workspace_store(self, *, path_override: Any = None) -> Json:
        override = self._normalize_workspace_store_path(path_override)
        if override is not None:
            self._workspace_store_path = override
        path = self._workspace_store_path
        if path is None:
            raise ValueError("workspace_store_path is not configured")
        try:
            payload = self._serialize_workspace_store_payload()
            # Read the file back at save time rather than caching the text
            # from load: an edit made on disk in between should be patched
            # onto, not silently reverted to what we last saw.
            existing_text: str | None = None
            if path.exists():
                try:
                    existing_text = path.read_text(encoding="utf-8")
                except OSError:
                    existing_text = None
            text = self._yaml_dump(payload, existing_text)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
            self._workspace_store_last_error = None
            self._workspace_store_last_saved_wall_s = time.time()
            self._workspace_store_dirty = False
            return {"saved_path": str(path), "workspace_count": len(self._workspaces)}
        except Exception as exc:
            self._workspace_store_last_error = str(exc)
            raise

    def _workspace_summary(self, workspace: WorkspaceRuntime) -> Json:
        c = workspace.compiled
        return {
            "workspace_id": c.workspace_id,
            "name": str(workspace.raw_config.get("name") or c.workspace_id),
            "enabled": bool(c.enabled),
            "revision": int(workspace.revision),
            "etag": str(workspace.etag),
            "stream": {"device_id": c.stream_key[0], "stream": c.stream_key[1]},
            "x_axis": workspace.x_axis.to_json(),
            "node_count": len(c.nodes),
            "node_output_types": dict(c.node_output_types),
            "outputs": [
                {
                    "output_id": out.output_id,
                    "node_id": out.node_id,
                    "kind": out.kind,
                    "label": out.label,
                }
                for out in c.outputs
            ],
            "processed_samples": int(workspace.processed_samples),
            "dropped_samples": int(workspace.dropped_samples),
            "graph": workspace.raw_config.get("graph", {}),
            "publish": workspace.raw_config.get("publish", {}),
        }

    def _publish_manager_event(
        self,
        *,
        topic: str,
        payload: Json,
        include_process_id: bool = True,
        include_ts: bool = True,
        severity: str | None = None,
        device_id: str | None = None,
        payload_is_clean: bool = False,
    ) -> None:
        # Hot-path callers (per-shot outputs) pass payload_is_clean=True when
        # every value was sanitised at build time; the recursive walk then
        # only costs time. json_dumps (orjson, OPT_SERIALIZE_NUMPY) also maps
        # NaN/Inf to null, so this is a belt-and-braces pass for other callers.
        safe_payload = dict(payload) if payload_is_clean else _sanitize_json(payload)
        if severity is not None and "severity" not in safe_payload:
            safe_payload["severity"] = str(severity)
        if device_id is not None and "device_id" not in safe_payload:
            safe_payload["device_id"] = str(device_id)
        sent = self._publish_process_event(
            topic=str(topic),
            payload=safe_payload,
            include_process_id=include_process_id,
            include_ts=include_ts,
        )
        if not sent:
            self._dropped_updates += 1

    def _publish_workspace_status(
        self,
        workspace_id: str,
        *,
        status: str,
        details: Json | None = None,
    ) -> None:
        payload: Json = {
            "workspace_id": workspace_id,
            "status": status,
        }
        if details:
            payload.update(details)
        self._publish_manager_event(
            topic="manager.stream_analysis.workspace_status",
            payload=payload,
        )

    def _publish_error(
        self,
        *,
        workspace_id: str | None,
        code: str,
        message: str,
        details: Json | None = None,
    ) -> None:
        payload: Json = {
            "code": str(code),
            "message": str(message),
        }
        if workspace_id is not None:
            payload["workspace_id"] = workspace_id
        if details:
            payload["details"] = details
        self._publish_manager_event(
            topic="manager.stream_analysis.error",
            payload=payload,
            severity="error",
        )

    def _rebuild_stream_index(self) -> None:
        out: dict[tuple[str, str], set[str]] = {}
        for workspace in self._workspaces.values():
            c = workspace.compiled
            if not c.enabled:
                continue
            out.setdefault(c.stream_key, set()).add(c.workspace_id)
        self._stream_to_workspaces = out
        self._reconcile_stream_runtime_keys()

    def _reconcile_stream_runtime_keys(self) -> None:
        active = set(self._stream_to_workspaces.keys())
        for key in list(self._readers.keys()):
            if key in active:
                continue
            reader = self._readers.pop(key, None)
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass
            self._last_seq.pop(key, None)
            self._stream_context.pop(key, None)
            self._context_by_seq.pop(key, None)

    def _put_workspace_from_config(
        self,
        config: Json,
        *,
        expected_revision: int | None,
        mark_dirty: bool,
        publish: bool,
    ) -> tuple[WorkspaceRuntime, list[str]]:
        """Compile and install a workspace, returning it and the reset nodes.

        The second element lists the stateful nodes whose accumulators did
        *not* survive this apply. Clients use it to decide which plots to
        blank: a panel only has to drop its cache when a node behind one of
        the outputs it consumes appears here.
        """
        compiled = compile_workspace_graph(config)
        existing = self._workspaces.get(compiled.workspace_id)
        self._validate_workspace_expected_revision(
            workspace_id=compiled.workspace_id,
            existing=existing,
            expected_revision=expected_revision,
        )
        dirty_nodes = (
            self._workspace_dirty_nodes(existing.compiled, compiled)
            if existing is not None
            else set(compiled.nodes.keys())
        )
        node_state = self._workspace_reused_node_state(
            existing=existing,
            compiled=compiled,
            dirty_nodes=dirty_nodes,
        )
        # `runtime.node_state` *is* `node_state`, and
        # `_workspace_init_stateful_nodes` fills the gaps in place — so
        # snapshot the carried-over ids before that runs.
        reused_node_ids = set(node_state)
        runtime = self._workspace_runtime_from_compiled(
            compiled=compiled,
            config=config,
            existing=existing,
            node_state=node_state,
        )
        self._workspace_init_stateful_nodes(runtime)
        reset_node_ids = sorted(
            node_id for node_id in runtime.node_state if node_id not in reused_node_ids
        )

        runtime.x_axis = self._resolve_stream_axis(compiled.stream_key)
        self._workspaces[compiled.workspace_id] = runtime
        self._prune_workspace_snapshot_outputs(runtime)
        # A node that lost its state must not leave a snapshot behind: a
        # client reconnecting after the apply would hydrate the pre-apply
        # histogram and show it against post-apply bins.
        for node_id in reset_node_ids:
            self._clear_workspace_snapshot_outputs(
                compiled.workspace_id, node_id=node_id
            )
        self._rebuild_stream_index()
        self._reconcile_trace_writers()
        if mark_dirty and self._workspace_store_path is not None:
            self._workspace_store_dirty = True
        if publish:
            self._publish_workspace_status(
                compiled.workspace_id,
                status="updated",
                details={
                    "workspace": self._workspace_summary(runtime),
                    "state_reset_node_ids": list(reset_node_ids),
                },
            )
        return runtime, reset_node_ids

    def _declared_stream_axis(self, stream_key: tuple[str, str]) -> Any:
        """The StreamAxis declared for this stream, or None."""
        device_id, stream_name = stream_key
        if self._manager is None:
            return None
        resp = self._manager.call(
            {"type": "device.config.list"},
            timeout_ms=self._axis_rpc_timeout_ms,
        )
        configs = _rpc_result_payload(resp)
        if not isinstance(configs, list):
            return None
        for item in configs:
            if not isinstance(item, dict):
                continue
            if str(item.get("device_id") or "").strip() != device_id:
                continue
            try:
                calls = stream_calls_from_json(item.get("stream_calls") or [])
            except Exception:
                return None
            for call in calls:
                for output in call.outputs or []:
                    if output.stream == stream_name:
                        return output.x_axis
        return None

    def _fetch_run_metadata(self, device_id: str) -> dict[str, Any] | None:
        """Run metadata for one device, or None if it cannot be collected.

        Uses the same ``collect_run_metadata`` device action as the HDF
        writer. It is a runner built-in rather than a driver method, and is
        read-only: it just invokes the device's declared ``run_meta_calls``.
        """
        if self._manager is None:
            return None
        resp = self._manager.call(
            {
                "type": "command",
                "device_id": device_id,
                "action": "collect_run_metadata",
                "params": {},
            },
            timeout_ms=self._axis_rpc_timeout_ms,
        )
        payload = _rpc_result_payload(resp)
        # The manager may wrap the runner envelope, giving result.result.
        # Only descend when this level actually looks like an envelope --
        # run metadata is a flat dict of scalars, but a device could still
        # declare a key literally named "result".
        if isinstance(payload, dict) and ("status" in payload or "ok" in payload):
            inner = payload.get("result")
            if isinstance(inner, dict):
                payload = inner
        return payload if isinstance(payload, dict) else None

    def _resolve_stream_axis(self, stream_key: tuple[str, str]) -> ResolvedStreamAxis:
        """Resolve a stream's x axis, caching per (device, stream).

        Never raises and never fails an apply: a stream that declares no axis,
        an offline device, or an unresolvable pointer all degrade to the
        sample index, with the reason carried on the resolved axis so the UI
        can surface it.
        """
        now = time.monotonic()
        cached = self._stream_axis_cache.get(stream_key)
        if cached is not None and cached[1] > now:
            return cached[0]

        try:
            declared = self._declared_stream_axis(stream_key)
        except Exception as exc:
            resolved = ResolvedStreamAxis(
                units=None,
                label=IDENTITY_AXIS.label,
                increment=1.0,
                origin=0.0,
                source="unresolved",
                error=f"stream config unavailable: {exc}",
            )
            self._stream_axis_cache[stream_key] = (
                resolved,
                now + self._stream_axis_ttl_s,
            )
            return resolved

        if declared is None:
            self._stream_axis_cache[stream_key] = (
                IDENTITY_AXIS,
                now + self._stream_axis_ttl_s,
            )
            return IDENTITY_AXIS

        run_metadata: dict[str, Any] | None = None
        error: str | None = None
        if declared.metadata_keys():
            try:
                run_metadata = self._fetch_run_metadata(stream_key[0])
            except Exception as exc:
                run_metadata = None
                error = f"collect_run_metadata failed: {exc}"
            if run_metadata is None and error is None:
                error = "collect_run_metadata returned no run metadata"

        resolved = resolve_stream_axis(declared, run_metadata)
        if error is not None:
            detail = f"{error}; {resolved.error}" if resolved.error else error
            resolved = replace(resolved, error=detail)
        self._stream_axis_cache[stream_key] = (resolved, now + self._stream_axis_ttl_s)
        return resolved

    def _refresh_stream_axes(self) -> list[Json]:
        """Drop cached axes and re-resolve for every live workspace."""
        self._stream_axis_cache.clear()
        out: list[Json] = []
        for workspace in self._workspaces.values():
            axis = self._resolve_stream_axis(workspace.compiled.stream_key)
            workspace.x_axis = axis
            entry: Json = {
                "workspace_id": workspace.compiled.workspace_id,
                "device_id": workspace.compiled.stream_key[0],
                "stream": workspace.compiled.stream_key[1],
            }
            entry.update(axis.to_json())
            out.append(entry)
        return out

    def _validate_workspace_expected_revision(
        self,
        *,
        workspace_id: str,
        existing: WorkspaceRuntime | None,
        expected_revision: int | None,
    ) -> None:
        if expected_revision is None:
            return
        if existing is None:
            if int(expected_revision) != 0:
                raise WorkspaceRevisionConflict(
                    workspace_id=workspace_id,
                    expected_revision=int(expected_revision),
                    current_revision=None,
                )
            return
        current_revision = int(existing.revision)
        if int(expected_revision) != current_revision:
            raise WorkspaceRevisionConflict(
                workspace_id=workspace_id,
                expected_revision=int(expected_revision),
                current_revision=current_revision,
            )

    @staticmethod
    def _workspace_dirty_nodes(
        old_compiled: CompiledWorkspace,
        new_compiled: CompiledWorkspace,
    ) -> set[str]:
        """Nodes whose accumulated state cannot survive into `new_compiled`.

        A stateful node's accumulator only means something relative to the
        values that fed it, so it stays valid iff the node itself is
        untouched *and* every upstream ancestor is untouched. Edits
        downstream (a fit's `every_n`) or off to the side (a new branch off
        the same source) cannot invalidate it.

        Seeded with the nodes that are new or changed in `op` / `params` /
        `inputs`, then propagated forward along `new_compiled.order`, which
        is already topologically sorted — so a single pass reaches every
        descendant.

        `order` is the *pruned* execution order, not every declared node.
        That is the right domain: `_workspace_init_stateful_nodes` walks the
        same list, so a node outside it never holds state to begin with, and
        every ancestor of an executed node is itself executed.
        """
        dirty: set[str] = set()
        for node_id in new_compiled.order:
            new_node = new_compiled.nodes[node_id]
            old_node = old_compiled.nodes.get(node_id)
            if (
                old_node is None
                or old_node.op != new_node.op
                or old_node.params != new_node.params
                or old_node.inputs != new_node.inputs
            ):
                dirty.add(node_id)
                continue
            if any(src in dirty for src in new_node.inputs.values()):
                dirty.add(node_id)
        return dirty

    @staticmethod
    def _workspace_reused_node_state(
        *,
        existing: WorkspaceRuntime | None,
        compiled: CompiledWorkspace,
        dirty_nodes: set[str],
    ) -> dict[str, Any]:
        if existing is None:
            return {}
        node_state: dict[str, Any] = {}
        for node_id, state in existing.node_state.items():
            if node_id in dirty_nodes:
                continue
            old_node = existing.compiled.nodes.get(node_id)
            new_node = compiled.nodes.get(node_id)
            if old_node is None or new_node is None:
                continue
            # `dirty_nodes` already covers these, but this function is the
            # last gate before a live accumulator is carried over — keep it
            # self-sufficient rather than trusting the caller's set.
            if old_node.op != new_node.op:
                continue
            if old_node.params != new_node.params:
                continue
            if old_node.inputs != new_node.inputs:
                continue
            node_state[node_id] = state
        return node_state

    def _workspace_runtime_from_compiled(
        self,
        *,
        compiled: CompiledWorkspace,
        config: Json,
        existing: WorkspaceRuntime | None,
        node_state: dict[str, Any],
    ) -> WorkspaceRuntime:
        revision = (existing.revision + 1) if existing is not None else 1
        runtime = WorkspaceRuntime(
            compiled=compiled,
            raw_config={},
            node_state=node_state,
            processed_samples=existing.processed_samples if existing else 0,
            dropped_samples=existing.dropped_samples if existing else 0,
            revision=revision,
            etag=self._workspace_etag(compiled.workspace_id, revision),
        )
        runtime.raw_config = self._workspace_normalized_raw_config(
            config=config,
            compiled=compiled,
        )
        return runtime

    @staticmethod
    def _workspace_normalized_raw_config(
        *,
        config: Json,
        compiled: CompiledWorkspace,
    ) -> Json:
        raw_cfg = _sanitize_json(dict(config))
        raw_cfg["workspace_id"] = compiled.workspace_id
        raw_cfg["enabled"] = bool(compiled.enabled)
        if not isinstance(raw_cfg.get("graph"), dict):
            raw_cfg["graph"] = {}
        if not isinstance(raw_cfg.get("publish"), dict):
            raw_cfg["publish"] = {}
        return raw_cfg

    def _workspace_init_stateful_nodes(self, runtime: WorkspaceRuntime) -> None:
        for node_id in runtime.compiled.order:
            if node_id in runtime.node_state:
                continue
            node = runtime.compiled.nodes[node_id]
            spec = OPS[node.op]
            if not spec.stateful:
                continue
            state = self._workspace_new_stateful_node(node)
            if state is not None:
                runtime.node_state[node_id] = state

    @staticmethod
    def _workspace_new_stateful_node(node: NodeSpec) -> Any:
        if node.op == "aggregate.bin_stats":
            return BinStatsState.from_params(node.params)
        if node.op == "aggregate.bin_ratio_stats":
            return BinRatioStatsState.from_params(node.params)
        if node.op == "aggregate.bin2d_stats":
            return Bin2DStatsState.from_params(node.params)
        if node.op == "trace.rolling_mean":
            return TraceRollingMeanState.from_params(node.params)
        if node.op == "trace.block_average":
            return TraceBlockAverageState.from_params(node.params)
        if node.op in {"fit.curve_1d", "fit.from_hist_agg"}:
            return FitCurve1DState.from_params(node.params)
        return None

    def _delete_workspace(
        self,
        workspace_id: str,
        *,
        expected_revision: int | None,
        mark_dirty: bool,
        publish: bool,
    ) -> bool:
        existing = self._workspaces.get(workspace_id)
        current_revision = existing.revision if existing is not None else None
        if expected_revision is not None:
            if current_revision is None or int(expected_revision) != int(
                current_revision
            ):
                raise WorkspaceRevisionConflict(
                    workspace_id=workspace_id,
                    expected_revision=int(expected_revision),
                    current_revision=(
                        int(current_revision) if current_revision is not None else None
                    ),
                )
        removed = self._workspaces.pop(workspace_id, None)
        self._clear_workspace_snapshot_outputs(workspace_id)
        self._reconcile_trace_writers()
        self._hist_last_emit_mono.pop(workspace_id, None)
        self._trace_last_emit_mono.pop(workspace_id, None)
        self._rebuild_stream_index()
        if removed is None:
            return False
        if mark_dirty and self._workspace_store_path is not None:
            self._workspace_store_dirty = True
        if publish:
            self._publish_workspace_status(workspace_id, status="deleted")
        return True

    def _allow_trace_outputs_for_workspace(
        self, workspace: WorkspaceRuntime, *, now_mono: float
    ) -> bool:
        if not any(out.kind == "trace" for out in workspace.compiled.outputs):
            return False
        if self._trace_output_period_s <= 0:
            return True
        workspace_id = workspace.compiled.workspace_id
        prev = self._trace_last_emit_mono.get(workspace_id)
        if prev is None or (now_mono - prev) >= self._trace_output_period_s:
            self._trace_last_emit_mono[workspace_id] = now_mono
            return True
        return False

    def _allow_hist_outputs_for_workspace(
        self, workspace: WorkspaceRuntime, *, now_mono: float
    ) -> bool:
        if not any(
            out.kind in {"hist_agg", "hist2d"} for out in workspace.compiled.outputs
        ):
            return False
        if self._hist_output_period_s <= 0:
            return True
        workspace_id = workspace.compiled.workspace_id
        prev = self._hist_last_emit_mono.get(workspace_id)
        if prev is None or (now_mono - prev) >= self._hist_output_period_s:
            self._hist_last_emit_mono[workspace_id] = now_mono
            return True
        return False

    @staticmethod
    def _trace_writer_key(workspace_id: str, output_id: str) -> tuple[str, str]:
        return (str(workspace_id).strip(), str(output_id).strip())

    @staticmethod
    def _snapshot_output_key(workspace_id: str, output_id: str) -> tuple[str, str]:
        return (str(workspace_id).strip(), str(output_id).strip())

    def _remember_latest_output(self, payload: Json) -> None:
        workspace_id = _normalize_id(payload.get("workspace_id"))
        output_id = _normalize_id(payload.get("output_id"))
        if workspace_id is None or output_id is None:
            return
        self._latest_output_payloads[
            self._snapshot_output_key(workspace_id, output_id)
        ] = _sanitize_json(dict(payload))

    def _remember_latest_output_clean(self, payload: Json) -> None:
        """Snapshot-store a payload whose values are already JSON-clean.

        Same shape as `_remember_latest_output` but skips the recursive
        `_sanitize_json` walk. Callers MUST guarantee that every value
        in the payload (including nested lists/dicts) is already free
        of NaN/Inf — typically because each upstream value-producing
        path sanitised at build time.

        Used by the trace-output snapshot path where the value list is
        sanitised inline in `_build_trace_snapshot_payload` (200k-point
        traces saw ~68 ms per snapshot walk in the bench; this path
        eliminates that).
        """
        workspace_id = _normalize_id(payload.get("workspace_id"))
        output_id = _normalize_id(payload.get("output_id"))
        if workspace_id is None or output_id is None:
            return
        self._latest_output_payloads[
            self._snapshot_output_key(workspace_id, output_id)
        ] = dict(payload)

    def _clear_workspace_snapshot_outputs(
        self, workspace_id: str, *, node_id: str | None = None
    ) -> None:
        workspace_id_text = str(workspace_id).strip()
        if not workspace_id_text:
            return
        if node_id is None:
            keys = [
                key
                for key in self._latest_output_payloads.keys()
                if key[0] == workspace_id_text
            ]
            for key in keys:
                self._latest_output_payloads.pop(key, None)
            return
        node_id_text = str(node_id).strip()
        if not node_id_text:
            return
        keys = []
        for key, payload in self._latest_output_payloads.items():
            if key[0] != workspace_id_text:
                continue
            if str(payload.get("node_id") or "").strip() != node_id_text:
                continue
            keys.append(key)
        for key in keys:
            self._latest_output_payloads.pop(key, None)

    def _prune_workspace_snapshot_outputs(self, workspace: WorkspaceRuntime) -> None:
        workspace_id = workspace.compiled.workspace_id
        valid_ids = {str(out.output_id) for out in workspace.compiled.outputs}
        keys = [
            key
            for key in self._latest_output_payloads.keys()
            if key[0] == workspace_id and key[1] not in valid_ids
        ]
        for key in keys:
            self._latest_output_payloads.pop(key, None)

    @staticmethod
    def _normalize_snapshot_filter_set(raw: Any) -> set[str] | None:
        if raw is None:
            return None
        values: set[str] = set()
        if isinstance(raw, str):
            for part in raw.split(","):
                text = part.strip()
                if text:
                    values.add(text)
        elif isinstance(raw, list):
            for item in raw:
                text = str(item or "").strip()
                if text:
                    values.add(text)
        else:
            text = str(raw or "").strip()
            if text:
                values.add(text)
        return values if values else None

    @staticmethod
    def _snapshot_trace_max_points(raw: Any) -> int | None:
        if raw is None:
            return None
        parsed = _normalize_int(raw)
        if parsed is None or parsed <= 0:
            return None
        return max(32, min(20000, int(parsed)))

    @staticmethod
    def _decimate_snapshot_trace(
        values_raw: Any, *, max_points: int
    ) -> list[float] | None:
        trace = _coerce_trace(values_raw)
        if trace is None:
            return None
        if trace.size <= int(max_points):
            return trace.astype(np.float64, copy=False).reshape(-1).tolist()
        step = max(1, int(math.ceil(float(trace.size) / float(max_points))))
        decimated = trace.reshape(-1)[::step]
        if decimated.size > 0 and float(decimated[-1]) != float(trace.reshape(-1)[-1]):
            decimated = np.concatenate([decimated, trace.reshape(-1)[-1:]])
        if decimated.size > int(max_points):
            decimated = decimated[: int(max_points)]
        return decimated.astype(np.float64, copy=False).tolist()

    def _workspace_snapshot_payload(self, params: Json) -> Json:
        workspace_id = _normalize_id(params.get("workspace_id"))
        if workspace_id is None:
            raise ValueError("workspace_id is required")
        workspace = self._workspaces.get(workspace_id)
        if workspace is None:
            raise KeyError(workspace_id)

        kinds_filter = self._normalize_snapshot_filter_set(params.get("kinds"))
        output_ids_filter = self._normalize_snapshot_filter_set(
            params.get("output_ids")
        )
        max_trace_points = self._snapshot_trace_max_points(
            params.get("max_trace_points")
        )

        outputs: list[Json] = []
        for output in workspace.compiled.outputs:
            if (
                output_ids_filter is not None
                and output.output_id not in output_ids_filter
            ):
                continue
            key = self._snapshot_output_key(workspace_id, output.output_id)
            cached = self._latest_output_payloads.get(key)
            if not isinstance(cached, dict):
                continue
            kind = str(cached.get("kind") or output.kind).strip()
            if kinds_filter is not None and kind not in kinds_filter:
                continue
            item_raw = dict(cached)
            if kind == "trace" and max_trace_points is not None:
                original_values = item_raw.get("value")
                values = self._decimate_snapshot_trace(
                    original_values, max_points=max_trace_points
                )
                if values is None:
                    continue
                original_len = (
                    len(original_values)
                    if isinstance(original_values, list)
                    else len(values)
                )
                item_raw["value"] = values
                item_raw["point_count"] = int(len(values))
                if int(original_len) > int(len(values)):
                    item_raw["truncated"] = True
            outputs.append(_sanitize_json(item_raw))

        return {
            "workspace_id": workspace_id,
            "revision": int(workspace.revision),
            "etag": str(workspace.etag),
            "outputs": outputs,
            "generated_ts": {"t_wall": time.time(), "t_mono": time.monotonic()},
        }

    def _active_trace_output_keys(self) -> set[tuple[str, str]]:
        active: set[tuple[str, str]] = set()
        for workspace in self._workspaces.values():
            if not workspace.compiled.enabled:
                continue
            for output in workspace.compiled.outputs:
                if output.kind != "trace":
                    continue
                active.add(
                    self._trace_writer_key(
                        workspace.compiled.workspace_id,
                        output.output_id,
                    )
                )
        return active

    def _drop_trace_writer(self, key: tuple[str, str]) -> None:
        writer = self._trace_writers.pop(key, None)
        if writer is None:
            return
        try:
            writer.close()
        except Exception:
            pass
        try:
            writer.unlink()
        except Exception:
            pass

    def _reconcile_trace_writers(self) -> None:
        active = self._active_trace_output_keys()
        for key in list(self._trace_writers.keys()):
            if key not in active:
                self._drop_trace_writer(key)

    @staticmethod
    def _safe_shm_token(raw: str) -> str:
        text = str(raw or "").strip()
        if not text:
            return "na"
        out = []
        for ch in text:
            if ch.isalnum():
                out.append(ch.lower())
            else:
                out.append("_")
        token = "".join(out).strip("_")
        if not token:
            token = "na"
        return token[:28]

    def _new_trace_shm_name(self, workspace_id: str, output_id: str) -> str:
        ws = self._safe_shm_token(workspace_id)
        out = self._safe_shm_token(output_id)
        suffix = uuid.uuid4().hex[:12]
        return f"ecsa_{ws}_{out}_{suffix}"

    def _ensure_trace_writer(
        self, *, workspace_id: str, output_id: str, point_count: int
    ) -> ShmRingWriter:
        key = self._trace_writer_key(workspace_id, output_id)
        point_count = max(1, int(point_count))
        expected_shape = (point_count,)
        writer = self._trace_writers.get(key)
        if writer is not None:
            if tuple(
                int(x) for x in writer.layout.shape
            ) == expected_shape and writer.layout.dtype == np.dtype("float64"):
                return writer
            self._drop_trace_writer(key)

        name = self._new_trace_shm_name(workspace_id, output_id)
        writer = ShmRingWriter.create(
            name=name,
            dtype="float64",
            shape=expected_shape,
            slot_count=int(self._trace_writer_slot_count),
            layout_version=2,
        )
        self._trace_writers[key] = writer
        return writer

    @staticmethod
    def _normalize_chunk_payload(raw: Any) -> tuple[str, str, str] | None:
        if not isinstance(raw, dict):
            return None
        device_id = _normalize_id(raw.get("device_id"))
        stream = _normalize_id(raw.get("stream"))
        shm_name = _normalize_id(raw.get("shm_name"))
        if device_id is None or stream is None or shm_name is None:
            return None
        return device_id, stream, shm_name

    def _ensure_reader(
        self,
        key: tuple[str, str],
        shm_name: str,
        *,
        initial_seq: int | None = None,
    ) -> ShmRingReader | None:
        reader = self._readers.get(key)
        if reader is not None and reader.name == shm_name:
            return reader
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass
        try:
            attached = ShmRingReader.attach(shm_name)
        except Exception:
            self._readers.pop(key, None)
            self._last_seq.pop(key, None)
            self._stream_context.pop(key, None)
            self._context_by_seq.pop(key, None)
            return None
        self._readers[key] = attached
        self._last_seq[key] = max(0, int(initial_seq or 1) - 1)
        self._stream_context.pop(key, None)
        self._context_by_seq.pop(key, None)
        return attached

    def _remember_context_for_seq(
        self,
        *,
        key: tuple[str, str],
        seq: int | None,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
    ) -> None:
        if seq is None:
            return
        bucket = self._context_by_seq.setdefault(key, OrderedDict())
        seq_key = int(seq)
        # If the seq already has an entry, remove it first so the new value
        # lands at the end of the insertion order; otherwise OrderedDict
        # would keep the old position and break the oldest-first invariant.
        if seq_key in bucket:
            del bucket[seq_key]
        bucket[seq_key] = (
            int(context_id) if context_id is not None else None,
            dict(context_fields) if isinstance(context_fields, dict) else None,
        )
        while len(bucket) > self._context_cache_limit:
            bucket.popitem(last=False)

    def _pop_context_for_seq(
        self, *, key: tuple[str, str], seq: int | None
    ) -> tuple[int | None, dict[str, Any] | None]:
        if seq is None:
            return None, None
        bucket = self._context_by_seq.get(key)
        if not bucket:
            return None, None
        item = bucket.pop(int(seq), None)
        if not bucket:
            self._context_by_seq.pop(key, None)
        if item is None:
            return None, None
        return item

    def _prune_context_cache(self, *, key: tuple[str, str], last_seq: int) -> None:
        bucket = self._context_by_seq.get(key)
        if not bucket:
            return
        stale = [seq for seq in bucket.keys() if int(seq) <= int(last_seq)]
        for seq in stale:
            bucket.pop(seq, None)
        if not bucket:
            self._context_by_seq.pop(key, None)

    @staticmethod
    def _decode_array(reader: ShmRingReader, event: Json) -> np.ndarray | None:
        payload = event.get("payload")
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            return None
        try:
            arr = np.frombuffer(payload, dtype=reader.layout.dtype)
            arr = arr.reshape(tuple(int(v) for v in reader.layout.shape))
        except Exception:
            return None
        return arr

    def _record_telemetry_sample(
        self, *, device_id: str, signal: str, t_mono_s: float, value: float
    ) -> None:
        key = (device_id, signal)
        samples = self._telemetry_history.setdefault(key, [])
        item = (float(t_mono_s), float(value))
        if not samples or item[0] >= samples[-1][0]:
            samples.append(item)
        else:
            idx = bisect.bisect_left(samples, item)
            samples.insert(idx, item)

        latest_t = samples[-1][0]
        max_age_s = float(self._telemetry_history_max_age_s)
        if math.isfinite(max_age_s) and max_age_s > 0:
            cutoff = latest_t - max_age_s
            trim_idx = bisect.bisect_left(samples, (cutoff, -math.inf))
            if trim_idx > 0:
                del samples[:trim_idx]

        max_points = int(self._telemetry_history_max_points)
        if max_points > 0 and len(samples) > max_points:
            del samples[: len(samples) - max_points]

    def _prune_telemetry_history(self, *, now_mono: float | None = None) -> None:
        if not self._telemetry_history:
            return
        now = float(now_mono) if now_mono is not None else float(time.monotonic())
        if now < (
            self._telemetry_history_last_prune_mono
            + self._telemetry_history_prune_period_s
        ):
            return
        self._telemetry_history_last_prune_mono = now
        max_age_s = float(self._telemetry_history_max_age_s)
        if not (math.isfinite(max_age_s) and max_age_s > 0):
            return
        cutoff = now - max_age_s
        for key in list(self._telemetry_history.keys()):
            samples = self._telemetry_history.get(key)
            if not samples:
                self._telemetry_history.pop(key, None)
                continue
            trim_idx = bisect.bisect_left(samples, (cutoff, -math.inf))
            if trim_idx > 0:
                del samples[:trim_idx]
            if not samples:
                self._telemetry_history.pop(key, None)

    def _ingest_telemetry_update(self, msg: Json) -> None:
        device_id = _normalize_id(msg.get("device_id"))
        signals = msg.get("signals")
        if device_id is None or not isinstance(signals, dict):
            return
        bundle_ts = msg.get("ts")
        bundle_t_mono_s = (
            _normalize_float(bundle_ts.get("t_mono"))
            if isinstance(bundle_ts, dict)
            else None
        )
        for signal_name, raw_signal in signals.items():
            signal = _normalize_id(signal_name)
            if signal is None or not isinstance(raw_signal, dict):
                continue
            value = _normalize_float(raw_signal.get("value"))
            if value is None:
                continue
            sig_ts = raw_signal.get("ts")
            t_mono_s = (
                _normalize_float(sig_ts.get("t_mono"))
                if isinstance(sig_ts, dict)
                else None
            )
            if t_mono_s is None:
                t_mono_s = bundle_t_mono_s
            if t_mono_s is None:
                t_mono_s = time.monotonic()
            self._record_telemetry_sample(
                device_id=device_id, signal=signal, t_mono_s=t_mono_s, value=value
            )
        self._prune_telemetry_history(now_mono=time.monotonic())

    def _lookup_telemetry_nearest(
        self,
        *,
        device_id: str,
        signal: str,
        event_t_mono_s: float | None,
        max_dt_s: float | None,
    ) -> float | None:
        samples = self._telemetry_history.get((device_id, signal))
        if not samples:
            return None
        target_t = (
            float(event_t_mono_s)
            if event_t_mono_s is not None and math.isfinite(event_t_mono_s)
            else float(time.monotonic())
        )
        idx = bisect.bisect_left(samples, (target_t, -math.inf))
        candidates: list[tuple[float, float]] = []
        if idx > 0:
            candidates.append(samples[idx - 1])
        if idx < len(samples):
            candidates.append(samples[idx])
        if not candidates:
            return None
        best_t, best_value = min(candidates, key=lambda item: abs(item[0] - target_t))
        cutoff = _normalize_float(max_dt_s)
        if cutoff is None:
            cutoff = 2.0
        if cutoff > 0 and abs(best_t - target_t) > cutoff:
            return None
        return float(best_value)

    def _execute_workspace_node(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        array: np.ndarray,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        include_hist_outputs: bool,
    ) -> tuple[int, int] | None:
        handlers = (
            self._execute_workspace_node_source_ops,
            self._execute_workspace_node_scalar_ops,
            self._execute_workspace_node_trace_ops,
            self._execute_workspace_node_fit_ops,
            self._execute_workspace_node_aggregate_ops,
        )
        for handler in handlers:
            handled, source_update = handler(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
                array=array,
                context_fields=context_fields,
                event_t_mono_s=event_t_mono_s,
                include_hist_outputs=include_hist_outputs,
            )
            if handled:
                return source_update
        raise RuntimeError(f"unexpected op {node.op!r}")

    def _execute_workspace_node_source_ops(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        array: np.ndarray,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        include_hist_outputs: bool,
    ) -> tuple[bool, tuple[int, int] | None]:
        del include_hist_outputs
        op = node.op
        if op == "source.stream":
            source_update = self._workspace_node_source_stream(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
                array=array,
            )
            return True, source_update
        if op == "source.records":
            values[node_id] = _structured_record_to_dict(array)
            return True, (0, 1)
        if op == "source.context_field":
            field = _normalize_id(node.params.get("field"))
            scalar = None
            if field is not None and isinstance(context_fields, dict):
                scalar = _normalize_float(context_fields.get(field))
            values[node_id] = scalar
            return True, None
        if op == "source.telemetry_nearest":
            did = _normalize_id(node.params.get("device_id"))
            signal = _normalize_id(node.params.get("signal"))
            max_dt_s = _normalize_float(node.params.get("max_dt_s", 2.0))
            if max_dt_s is None or max_dt_s <= 0:
                max_dt_s = 2.0
            scalar = None
            if did is not None and signal is not None:
                scalar = self._lookup_telemetry_nearest(
                    device_id=did,
                    signal=signal,
                    event_t_mono_s=event_t_mono_s,
                    max_dt_s=max_dt_s,
                )
            values[node_id] = scalar
            return True, None
        return False, None

    def _workspace_node_source_stream(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        array: np.ndarray,
    ) -> tuple[int, int]:
        mode = _parse_stream_source_mode(node.params.get("channel_mode"))
        if mode == "single":
            selected = _parse_channel_indices(node.params.get("channel_indices"))
            if selected and len(selected) > 0:
                channel_index = int(selected[0])
            else:
                channel_index_raw = _normalize_int(node.params.get("channel_index"))
                channel_index = 0 if channel_index_raw is None else channel_index_raw
            trace, channel_count, actual_index = _select_trace(array, channel_index)
            source_channel_index = actual_index
            source_channel_count = channel_count
        else:
            reducer = "sum" if mode == "sum" else "mean"
            trace, channel_count, selected = _reduce_trace_channels(
                array,
                reducer=reducer,
                channel_indices_raw=node.params.get("channel_indices"),
            )
            source_channel_count = channel_count
            source_channel_index = int(selected[0]) if selected else 0
        if trace.size > self._max_payload_points:
            trace = trace[: self._max_payload_points]
            workspace.dropped_samples += 1
            self._dropped_updates += 1
        values[node_id] = trace
        return source_channel_index, source_channel_count

    def _execute_workspace_node_scalar_ops(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        array: np.ndarray,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        include_hist_outputs: bool,
    ) -> tuple[bool, tuple[int, int] | None]:
        del workspace, array, context_fields, event_t_mono_s, include_hist_outputs
        op_name = {
            "scalar.add": "add",
            "scalar.subtract": "subtract",
            "scalar.multiply": "multiply",
            "scalar.divide": "divide",
        }.get(node.op)
        if op_name is not None:
            values[node_id] = execute_scalar_binary(
                values.get(node.inputs["a"]),
                values.get(node.inputs["b"]),
                op=op_name,
            )
            return True, None
        if node.op == "scalar.threshold":
            threshold, mode = _validate_scalar_threshold_params(node.params)
            values[node_id] = execute_scalar_threshold(
                values.get(node.inputs["x"]),
                threshold=threshold,
                mode=mode,
            )
            return True, None
        if node.op == "record.field":
            record = values.get(node.inputs["record"])
            field = _normalize_id(node.params.get("field"))
            value = record.get(field) if isinstance(record, dict) and field else None
            values[node_id] = _normalize_float(value)
            return True, None
        if node.op == "record.filter_eq":
            record = values.get(node.inputs["record"])
            field = _normalize_id(node.params.get("field"))
            expected = node.params.get("value")
            actual = record.get(field) if isinstance(record, dict) and field else None
            values[node_id] = 1.0 if actual == expected else 0.0
            return True, None
        return False, None

    def _execute_workspace_node_trace_ops(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        array: np.ndarray,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        include_hist_outputs: bool,
    ) -> tuple[bool, tuple[int, int] | None]:
        del array, context_fields, event_t_mono_s, include_hist_outputs
        op = node.op
        if op == "trace.divide":
            values[node_id] = execute_trace_divide(
                values.get(node.inputs["a"]),
                values.get(node.inputs["b"]),
            )
            return True, None
        scalar_op = {
            "trace.add_scalar": "add",
            "trace.subtract_scalar": "subtract",
            "trace.multiply_scalar": "multiply",
            "trace.divide_scalar": "divide",
        }.get(op)
        if scalar_op is not None:
            values[node_id] = execute_trace_scalar_math(
                values.get(node.inputs["trace"]),
                values.get(node.inputs["scalar"]),
                op=scalar_op,
            )
            return True, None
        if op == "trace.rolling_mean":
            src = values.get(node.inputs["trace"])
            state = workspace.node_state.get(node_id)
            if not isinstance(state, TraceRollingMeanState):
                state = TraceRollingMeanState.from_params(node.params)
                workspace.node_state[node_id] = state
            values[node_id] = state.update(src)
            return True, None
        if op == "trace.block_average":
            src = values.get(node.inputs["trace"])
            block_state = workspace.node_state.get(node_id)
            if not isinstance(block_state, TraceBlockAverageState):
                block_state = TraceBlockAverageState.from_params(node.params)
                workspace.node_state[node_id] = block_state
            values[node_id] = block_state.update(src)
            return True, None
        if op in _TIME_PARAM_OPS:
            values[node_id] = _execute_trace_window_op(
                node,
                values.get(node.inputs["trace"]),
                self._workspace_x_axis(workspace),
            )
            return True, None
        return self._execute_workspace_node_trace_unary_ops(
            node=node,
            node_id=node_id,
            values=values,
        )

    @staticmethod
    def _execute_workspace_node_trace_unary_ops(
        *,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
    ) -> tuple[bool, tuple[int, int] | None]:
        op = node.op
        src = values.get(node.inputs["trace"]) if "trace" in node.inputs else None
        if op == "trace.decimate":
            values[node_id] = execute_trace_decimate(src, node.params)
            return True, None
        if op == "trace.gate":
            values[node_id] = execute_trace_gate(
                src, gate_open=_workspace_node_gate_open(node, values)
            )
            return True, None
        if op == "trace.scale":
            values[node_id] = execute_trace_scale(src, node.params)
            return True, None
        return False, None

    def _execute_workspace_node_fit_ops(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        array: np.ndarray,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        include_hist_outputs: bool,
    ) -> tuple[bool, tuple[int, int] | None]:
        del array, context_fields, event_t_mono_s, include_hist_outputs
        if node.op == "fit.curve_1d":
            values[node_id] = self._execute_workspace_fit_curve_1d(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
            )
            return True, None
        if node.op == "fit.from_hist_agg":
            values[node_id] = self._execute_workspace_fit_from_hist(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
            )
            return True, None
        if node.op == "fit.param":
            fit_val = values.get(node.inputs["fit"])
            values[node_id] = execute_fit_param(fit_val, node.params)
            return True, None
        if node.op == "fit.params":
            fit_val = values.get(node.inputs["fit"])
            values[node_id] = execute_fit_params(fit_val)
            return True, None
        return self._execute_workspace_node_fit_extract_ops(
            node=node,
            node_id=node_id,
            values=values,
        )

    @staticmethod
    def _execute_workspace_node_fit_extract_ops(
        *,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
    ) -> tuple[bool, tuple[int, int] | None]:
        fit_ops: dict[str, Callable[[Any], Any]] = {
            "fit.yhat": execute_fit_yhat,
            "fit.xhat": execute_fit_xhat,
            "fit.yhat_dense": execute_fit_yhat_dense,
            "fit.xhat_dense": execute_fit_xhat_dense,
        }
        func = fit_ops.get(node.op)
        if func is None:
            return False, None
        fit_val = values.get(node.inputs["fit"])
        values[node_id] = func(fit_val)
        return True, None

    def _refresh_active_stream_axes(self) -> None:
        """Re-resolve every active declared axis.

        This both recovers axes that were unavailable during workspace apply
        and picks up a runtime sample-rate or trigger-delay change. Streams
        with no axis declaration keep the identity axis and incur no periodic
        device RPC. Runs from the poll loop, never from the frame path.
        """
        active = [
            workspace
            for workspace in self._workspaces.values()
            if workspace.x_axis.source != "identity"
        ]
        if not active:
            return
        keys = {workspace.compiled.stream_key for workspace in active}
        resolved_by_key: dict[tuple[str, str], ResolvedStreamAxis] = {}
        for key in keys:
            self._stream_axis_cache.pop(key, None)
            try:
                resolved_by_key[key] = self._resolve_stream_axis(key)
            except Exception:
                # Never let a background refresh take down the poll loop.
                continue
        for workspace in active:
            resolved = resolved_by_key.get(workspace.compiled.stream_key)
            if resolved is not None:
                workspace.x_axis = resolved

    def _stream_axis_refresh_period_s(self) -> float:
        """Sooner while an axis is unresolved: windows in seconds give no
        results until it is, e.g. while a digitizer restarts."""
        waiting = any(
            workspace.x_axis.source == "unresolved"
            for workspace in self._workspaces.values()
        )
        return min(5.0, self._stream_axis_refresh_s) if waiting else self._stream_axis_refresh_s

    def _workspace_x_axis(self, workspace: WorkspaceRuntime) -> ResolvedStreamAxis:
        """The sample axis a fit against ``__sample_index__`` should use.

        Seam for per-frame metadata: when a driver reports the sample period
        and record start time alongside each frame (see
        PXIE_PER_FRAME_METADATA_PLAN.md), override the workspace-level axis
        from the current frame here. Nothing else in the fit path needs to
        change.
        """
        return workspace.x_axis

    def _execute_workspace_fit_curve_1d(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
    ) -> dict[str, Any] | None:
        y_raw = values.get(node.inputs["y"])
        x_input = str(node.inputs.get("x") or "").strip()
        axis: ResolvedStreamAxis | None = None
        if x_input == SAMPLE_INDEX_INPUT_TOKEN:
            axis = self._workspace_x_axis(workspace)
            if axis.source == "unresolved":
                # A declared physical axis must never silently change units to
                # sample indices. No fit is safer than a numerically plausible
                # result with the wrong coordinate system.
                return None
            y_trace = _coerce_trace(y_raw)
            x_raw = (
                axis_values(axis, int(y_trace.size)) if y_trace is not None else None
            )
        else:
            x_raw = values.get(node.inputs["x"])
        state = workspace.node_state.get(node_id)
        if not isinstance(state, FitCurve1DState):
            state = FitCurve1DState.from_params(node.params)
            workspace.node_state[node_id] = state
        gate_open = _workspace_node_gate_open(node, values)
        return execute_fit_curve_1d(
            state=state,
            x_raw=x_raw,
            y_raw=y_raw,
            gate_raw=1.0 if gate_open else 0.0,
            axis=axis,
        )

    def _execute_workspace_fit_from_hist(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
    ) -> dict[str, Any] | None:
        hist_val = values.get(node.inputs["hist"])
        state = workspace.node_state.get(node_id)
        if not isinstance(state, FitCurve1DState):
            state = FitCurve1DState.from_params(node.params)
            workspace.node_state[node_id] = state
        (
            _model,
            _baseline_mode,
            _every_n,
            _sigma_y,
            _dense_eval_points,
            y_source,
            chi2_sigma_source,
            min_count,
            x_min,
            x_max,
        ) = _validate_fit_from_hist_params(node.params)
        gate_open = _workspace_node_gate_open(node, values)
        return execute_fit_from_hist_agg(
            state=state,
            hist_raw=hist_val,
            gate_raw=1.0 if gate_open else 0.0,
            y_source=y_source,
            chi2_sigma_source=chi2_sigma_source,
            min_count=min_count,
            x_min=x_min,
            x_max=x_max,
        )

    def _execute_workspace_node_aggregate_ops(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        array: np.ndarray,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        include_hist_outputs: bool,
    ) -> tuple[bool, tuple[int, int] | None]:
        del array, context_fields, event_t_mono_s
        if node.op == "aggregate.bin_stats":
            values[node_id] = self._execute_workspace_aggregate_bin_stats(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
                include_hist_outputs=include_hist_outputs,
            )
            return True, None
        if node.op == "aggregate.bin_ratio_stats":
            values[node_id] = self._execute_workspace_aggregate_bin_ratio_stats(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
                include_hist_outputs=include_hist_outputs,
            )
            return True, None
        if node.op == "hist.divide":
            values[node_id] = execute_hist_divide(
                values.get(node.inputs["numerator"]),
                values.get(node.inputs["denominator"]),
                node.params,
            )
            return True, None
        if node.op == "aggregate.bin2d_stats":
            values[node_id] = self._execute_workspace_aggregate_bin2d_stats(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
                include_hist_outputs=include_hist_outputs,
            )
            return True, None
        return False, None

    def _execute_workspace_aggregate_bin_stats(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        include_hist_outputs: bool,
    ) -> Json | None:
        x_val = values.get(node.inputs["x"])
        y_val = values.get(node.inputs["y"])
        state = workspace.node_state.get(node_id)
        if not isinstance(state, BinStatsState):
            state = BinStatsState.from_params(node.params)
            workspace.node_state[node_id] = state
        last_sample = (
            state.update_sample(x_val, y_val)
            if _workspace_node_gate_open(node, values)
            else None
        )
        if not include_hist_outputs:
            return None
        return state.payload(last_sample=last_sample)

    def _execute_workspace_aggregate_bin_ratio_stats(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        include_hist_outputs: bool,
    ) -> Json | None:
        state = workspace.node_state.get(node_id)
        if not isinstance(state, BinRatioStatsState):
            state = BinRatioStatsState.from_params(node.params)
            workspace.node_state[node_id] = state
        last_sample = (
            state.update_sample(
                values.get(node.inputs["x"]),
                values.get(node.inputs["numerator"]),
                values.get(node.inputs["denominator"]),
            )
            if _workspace_node_gate_open(node, values)
            else None
        )
        if not include_hist_outputs:
            return None
        return state.payload(last_sample=last_sample)

    def _execute_workspace_aggregate_bin2d_stats(
        self,
        *,
        workspace: WorkspaceRuntime,
        node: NodeSpec,
        node_id: str,
        values: dict[str, Any],
        include_hist_outputs: bool,
    ) -> Json | None:
        x_val = values.get(node.inputs["x"])
        y_val = values.get(node.inputs["y"])
        z_val = values.get(node.inputs["z"])
        state = workspace.node_state.get(node_id)
        if not isinstance(state, Bin2DStatsState):
            state = Bin2DStatsState.from_params(node.params)
            workspace.node_state[node_id] = state
        last_sample = (
            state.update_sample(x_val, y_val, z_val)
            if _workspace_node_gate_open(node, values)
            else None
        )
        if not include_hist_outputs:
            return None
        return state.payload(last_sample=last_sample)

    def _build_workspace_output_payloads(
        self,
        *,
        workspace: WorkspaceRuntime,
        values: dict[str, Any],
        include_hist_outputs: bool,
        include_trace_outputs: bool,
    ) -> list[Json]:
        outputs: list[Json] = []
        for output in workspace.compiled.outputs:
            payload = self._build_workspace_output_payload(
                workspace=workspace,
                output=output,
                raw_value=values.get(output.node_id),
                include_hist_outputs=include_hist_outputs,
                include_trace_outputs=include_trace_outputs,
            )
            if payload is not None:
                outputs.append(payload)
        return outputs

    def _build_workspace_output_payload(
        self,
        *,
        workspace: WorkspaceRuntime,
        output: PublishOutput,
        raw_value: Any,
        include_hist_outputs: bool,
        include_trace_outputs: bool,
    ) -> Json | None:
        parsed = self._normalize_workspace_output_value(
            output=output,
            raw_value=raw_value,
            include_hist_outputs=include_hist_outputs,
            include_trace_outputs=include_trace_outputs,
        )
        if parsed is None:
            return None
        value, point_count, truncated = parsed
        payload: Json = {
            "workspace_id": workspace.compiled.workspace_id,
            "output_id": output.output_id,
            "node_id": output.node_id,
            "kind": output.kind,
            "value": value,
        }
        if point_count is not None:
            payload["point_count"] = int(point_count)
        if truncated:
            payload["truncated"] = True
        return payload

    def _normalize_workspace_output_value(
        self,
        *,
        output: PublishOutput,
        raw_value: Any,
        include_hist_outputs: bool,
        include_trace_outputs: bool,
    ) -> tuple[Any, int | None, bool] | None:
        if output.kind == "scalar":
            return self._normalize_workspace_scalar_output(raw_value)
        if output.kind in {"hist_agg", "hist2d"}:
            return self._normalize_workspace_hist_output(
                raw_value,
                include_hist_outputs=include_hist_outputs,
            )
        if output.kind in {"params_map", "fit_1d"}:
            return self._normalize_workspace_map_output(raw_value)
        if output.kind == "trace":
            return self._normalize_workspace_trace_output(
                raw_value,
                include_trace_outputs=include_trace_outputs,
            )
        return None

    @staticmethod
    def _normalize_workspace_scalar_output(
        raw_value: Any,
    ) -> tuple[float, None, bool] | None:
        scalar = _normalize_float(raw_value)
        if scalar is None:
            return None
        return float(scalar), None, False

    @staticmethod
    def _normalize_workspace_hist_output(
        raw_value: Any,
        *,
        include_hist_outputs: bool,
    ) -> tuple[Json, None, bool] | None:
        if not include_hist_outputs or not isinstance(raw_value, dict):
            return None
        # BinStatsState / BinRatioStatsState / Bin2DStatsState.payload() and
        # execute_hist_divide already return _sanitize_json'd dicts.
        return dict(raw_value), None, False

    @staticmethod
    def _normalize_workspace_map_output(
        raw_value: Any,
    ) -> tuple[Json, None, bool] | None:
        if not isinstance(raw_value, dict):
            return None
        return _sanitize_json(dict(raw_value)), None, False

    def _normalize_workspace_trace_output(
        self,
        raw_value: Any,
        *,
        include_trace_outputs: bool,
    ) -> tuple[np.ndarray, int, bool] | None:
        if not include_trace_outputs:
            return None
        trace = _coerce_trace(raw_value)
        if trace is None:
            return None
        truncated = False
        if trace.size > self._max_payload_points:
            trace = trace[: self._max_payload_points]
            truncated = True
        return trace, int(trace.size), truncated

    def _execute_workspace_event(
        self,
        *,
        workspace: WorkspaceRuntime,
        array: np.ndarray,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        include_hist_outputs: bool = True,
        include_trace_outputs: bool = True,
    ) -> list[Json]:
        values: dict[str, Any] = {}

        for node_id in workspace.compiled.order:
            node = workspace.compiled.nodes[node_id]
            # Return value (per-node "source update" channel metadata) is no
            # longer consumed — output payloads don't carry channel_index/count.
            self._execute_workspace_node(
                workspace=workspace,
                node=node,
                node_id=node_id,
                values=values,
                array=array,
                context_fields=context_fields,
                event_t_mono_s=event_t_mono_s,
                include_hist_outputs=include_hist_outputs,
            )

        return self._build_workspace_output_payloads(
            workspace=workspace,
            values=values,
            include_hist_outputs=include_hist_outputs,
            include_trace_outputs=include_trace_outputs,
        )

    def _publish_output_update(
        self,
        *,
        output: Json,
        seq: int | None,
        t0_mono_ns: int | None,
        t0_wall_ns: int | None,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
        device_id: str,
        stream: str,
    ) -> None:
        kind = str(output.get("kind") or "").strip()
        if kind == "trace":
            self._publish_trace_output_update(
                output=output,
                context_id=context_id,
                context_fields=context_fields,
                device_id=device_id,
                stream=stream,
                t0_mono_ns=t0_mono_ns,
                t0_wall_ns=t0_wall_ns,
            )
            return

        payload = self._build_non_trace_output_payload(
            output=output,
            seq=seq,
            t0_mono_ns=t0_mono_ns,
            t0_wall_ns=t0_wall_ns,
            context_id=context_id,
            context_fields=context_fields,
            device_id=device_id,
            stream=stream,
        )
        if context_id is not None:
            payload["context_id"] = int(context_id)
        if context_fields:
            payload["context_fields"] = _sanitize_json(dict(context_fields))
        # Every field is already JSON-clean here: scalar values come from
        # _normalize_float (finite or dropped), hist/hist2d values are
        # sanitised by their state's payload() / execute_hist_divide, map
        # outputs by _normalize_workspace_map_output, context_fields just
        # above, and the header fields are ints/strs. Skip the two further
        # recursive walks (snapshot store + publish) on this per-shot path.
        self._remember_latest_output_clean(payload)

        self._publish_manager_event(
            topic="manager.stream_analysis.output",
            payload=payload,
            payload_is_clean=True,
        )

    def _publish_trace_output_update(
        self,
        *,
        output: Json,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
        device_id: str,
        stream: str,
        t0_mono_ns: int | None,
        t0_wall_ns: int | None,
    ) -> None:
        workspace_id = _normalize_id(output.get("workspace_id"))
        output_id = _normalize_id(output.get("output_id"))
        node_id = _normalize_id(output.get("node_id"))
        trace_raw = output.get("value")
        trace = _coerce_trace(trace_raw)
        if (
            workspace_id is None
            or output_id is None
            or node_id is None
            or trace is None
            or trace.size <= 0
        ):
            return
        writer = self._ensure_trace_writer(
            workspace_id=workspace_id,
            output_id=output_id,
            point_count=int(trace.size),
        )
        t0_mono_out = int(t0_mono_ns) if t0_mono_ns is not None else int(now_mono_ns())
        t0_wall_out = int(t0_wall_ns) if t0_wall_ns is not None else int(now_wall_ns())
        try:
            trace_seq = writer.write(
                np.asarray(trace, dtype=np.float64).reshape(-1),
                t0_mono_ns=t0_mono_out,
                t0_wall_ns=t0_wall_out,
            )
        except Exception:
            return

        descriptor = self._build_trace_descriptor_payload(
            output=output,
            workspace_id=workspace_id,
            output_id=output_id,
            node_id=node_id,
            trace=trace,
            trace_seq=trace_seq,
            writer_name=writer.name,
            context_id=context_id,
            context_fields=context_fields,
            device_id=device_id,
            stream=stream,
            t0_mono_out=t0_mono_out,
            t0_wall_out=t0_wall_out,
        )
        snapshot_payload = self._build_trace_snapshot_payload(
            output=output,
            workspace_id=workspace_id,
            output_id=output_id,
            node_id=node_id,
            trace=trace,
            trace_seq=trace_seq,
            context_id=context_id,
            context_fields=context_fields,
            device_id=device_id,
            stream=stream,
            t0_mono_out=t0_mono_out,
            t0_wall_out=t0_wall_out,
        )
        # PerfI: `_build_trace_snapshot_payload` sanitises the value
        # list inline and context_fields are sanitised at line 4533;
        # remaining header fields are ints/strs. Snapshot-store can
        # skip the recursive walk that `_remember_latest_output` does.
        self._remember_latest_output_clean(snapshot_payload)
        self._publish_manager_event(
            topic="manager.stream_analysis.trace_ready",
            payload=descriptor,
        )

    @staticmethod
    def _build_trace_descriptor_payload(
        *,
        output: Json,
        workspace_id: str,
        output_id: str,
        node_id: str,
        trace: np.ndarray,
        trace_seq: int,
        writer_name: str,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
        device_id: str,
        stream: str,
        t0_mono_out: int,
        t0_wall_out: int,
    ) -> Json:
        descriptor: Json = {
            "version": 1,
            "workspace_id": workspace_id,
            "output_id": output_id,
            "node_id": node_id,
            "kind": "trace",
            "device_id": device_id,
            "stream": stream,
            "shm_name": writer_name,
            "seq": int(trace_seq),
            "t0_mono_ns": t0_mono_out,
            "t0_wall_ns": t0_wall_out,
            "dtype": "float64",
            "shape": [int(trace.size)],
            "point_count": int(trace.size),
        }
        if bool(output.get("truncated")):
            descriptor["truncated"] = True
        if context_id is not None:
            descriptor["context_id"] = int(context_id)
        if context_fields:
            descriptor["context_fields"] = _sanitize_json(dict(context_fields))
        return descriptor

    @staticmethod
    def _build_trace_snapshot_payload(
        *,
        output: Json,
        workspace_id: str,
        output_id: str,
        node_id: str,
        trace: np.ndarray,
        trace_seq: int,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
        device_id: str,
        stream: str,
        t0_mono_out: int,
        t0_wall_out: int,
    ) -> Json:
        # PerfI: sanitise the values list inline so the snapshot-store
        # path below (`_remember_latest_output_clean`) can skip the
        # recursive _sanitize_json walk over a 200k-point list per
        # frame (~68 ms/walk in the bench).
        #
        # Fast path: when the trace has no non-finite values (the
        # common case), `np.isfinite(arr).all()` is one vectorised
        # check; the list is produced by a single `.tolist()` call
        # as before. Slow path only triggers when there's actual
        # NaN/Inf to scrub.
        value_arr = trace.astype(np.float64, copy=False).reshape(-1)
        value_list: list[float | None]
        if value_arr.size == 0 or np.isfinite(value_arr).all():
            value_list = list(value_arr.tolist())
        else:
            value_list = list(value_arr.tolist())
            for i, x in enumerate(value_list):
                if x is not None and not math.isfinite(x):
                    value_list[i] = None
        snapshot_payload: Json = {
            "version": 1,
            "workspace_id": workspace_id,
            "output_id": output_id,
            "node_id": node_id,
            "kind": "trace",
            "device_id": device_id,
            "stream": stream,
            "seq": int(trace_seq),
            "t0_mono_ns": t0_mono_out,
            "t0_wall_ns": t0_wall_out,
            "value": value_list,
            "point_count": int(trace.size),
        }
        if bool(output.get("truncated")):
            snapshot_payload["truncated"] = True
        if context_id is not None:
            snapshot_payload["context_id"] = int(context_id)
        if context_fields:
            snapshot_payload["context_fields"] = _sanitize_json(dict(context_fields))
        return snapshot_payload

    @staticmethod
    def _build_non_trace_output_payload(
        *,
        output: Json,
        seq: int | None,
        t0_mono_ns: int | None,
        t0_wall_ns: int | None,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
        device_id: str,
        stream: str,
    ) -> Json:
        del context_id, context_fields
        return {
            "version": 1,
            "device_id": device_id,
            "stream": stream,
            "seq": seq,
            "t0_mono_ns": t0_mono_ns,
            "t0_wall_ns": t0_wall_ns,
            **output,
        }

    @staticmethod
    def _filter_chunk_events_for_message(
        *, events_all: list[Json], msg_seq: int | None
    ) -> list[Json]:
        if msg_seq is None:
            return events_all
        events: list[Json] = []
        for event in events_all:
            seq = _normalize_int(event.get("seq"))
            if seq is None:
                continue
            if seq <= msg_seq:
                events.append(event)
        return events

    def _process_chunk_events(
        self,
        *,
        key: tuple[str, str],
        workspace_ids: set[str],
        events: list[Json],
        msg_seq: int | None,
        msg_context_id: int | None,
        msg_context_fields: dict[str, Any] | None,
        current_context_id: int | None,
        current_context_fields: dict[str, Any] | None,
        device_id: str,
        stream: str,
        initial_latest_seq: int,
    ) -> tuple[int, int | None, dict[str, Any] | None]:
        latest_seq = initial_latest_seq
        for event_index, event in enumerate(events):
            seq = _normalize_int(event.get("seq"))
            latest_seq = self._max_seq(latest_seq, seq)
            (
                event_context_id,
                event_context_fields,
                current_context_id,
                current_context_fields,
            ) = self._resolve_chunk_event_context(
                key=key,
                seq=seq,
                msg_seq=msg_seq,
                msg_context_id=msg_context_id,
                msg_context_fields=msg_context_fields,
                current_context_id=current_context_id,
                current_context_fields=current_context_fields,
            )
            array = self._decode_array(self._readers[key], event)
            if array is None:
                continue
            t0_mono_ns = _normalize_int(event.get("t0_mono_ns"))
            t0_wall_ns = _normalize_int(event.get("t0_wall_ns"))
            event_t_mono_s = (
                float(t0_mono_ns) * 1e-9 if t0_mono_ns is not None else None
            )
            is_last_event = event_index == (len(events) - 1)
            self._process_chunk_event_workspaces(
                workspace_ids=workspace_ids,
                array=array,
                seq=seq,
                t0_mono_ns=t0_mono_ns,
                t0_wall_ns=t0_wall_ns,
                context_id=event_context_id,
                context_fields=event_context_fields,
                event_t_mono_s=event_t_mono_s,
                is_last_event=is_last_event,
                device_id=device_id,
                stream=stream,
            )
        return latest_seq, current_context_id, current_context_fields

    @staticmethod
    def _max_seq(current: int, seq: int | None) -> int:
        if seq is None:
            return current
        return max(current, seq)

    def _resolve_chunk_event_context(
        self,
        *,
        key: tuple[str, str],
        seq: int | None,
        msg_seq: int | None,
        msg_context_id: int | None,
        msg_context_fields: dict[str, Any] | None,
        current_context_id: int | None,
        current_context_fields: dict[str, Any] | None,
    ) -> tuple[
        int | None,
        dict[str, Any] | None,
        int | None,
        dict[str, Any] | None,
    ]:
        event_context_id, event_context_fields = self._pop_context_for_seq(
            key=key,
            seq=seq,
        )
        if (
            event_context_fields is None
            and event_context_id is None
            and msg_seq is not None
            and seq == msg_seq
        ):
            # Common case: this chunk-ready message carries the event context.
            event_context_id = msg_context_id
            event_context_fields = msg_context_fields
        if event_context_fields is None and event_context_id is None:
            event_context_id = current_context_id
            event_context_fields = current_context_fields
            return (
                event_context_id,
                event_context_fields,
                current_context_id,
                current_context_fields,
            )
        next_context_fields = (
            dict(event_context_fields)
            if isinstance(event_context_fields, dict)
            else None
        )
        return (
            event_context_id,
            event_context_fields,
            event_context_id,
            next_context_fields,
        )

    def _process_chunk_event_workspaces(
        self,
        *,
        workspace_ids: set[str],
        array: np.ndarray,
        seq: int | None,
        t0_mono_ns: int | None,
        t0_wall_ns: int | None,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
        event_t_mono_s: float | None,
        is_last_event: bool,
        device_id: str,
        stream: str,
    ) -> None:
        now_mono = time.monotonic()
        for workspace_id in list(workspace_ids):
            workspace = self._workspaces.get(workspace_id)
            if workspace is None or not workspace.compiled.enabled:
                continue
            include_hist_outputs = self._allow_hist_outputs_for_workspace(
                workspace,
                now_mono=now_mono,
            )
            include_trace_outputs = False
            if is_last_event:
                include_trace_outputs = self._allow_trace_outputs_for_workspace(
                    workspace,
                    now_mono=now_mono,
                )
            try:
                output_payloads = self._execute_workspace_event(
                    workspace=workspace,
                    array=array,
                    context_fields=context_fields,
                    event_t_mono_s=event_t_mono_s,
                    include_hist_outputs=include_hist_outputs,
                    include_trace_outputs=include_trace_outputs,
                )
            except Exception as exc:
                workspace.dropped_samples += 1
                self._publish_error(
                    workspace_id=workspace_id,
                    code="workspace_runtime_error",
                    message=str(exc),
                )
                continue
            workspace.processed_samples += 1
            self._processed_updates += 1
            self._publish_workspace_outputs(
                output_payloads=output_payloads,
                seq=seq,
                t0_mono_ns=t0_mono_ns,
                t0_wall_ns=t0_wall_ns,
                context_id=context_id,
                context_fields=context_fields,
                device_id=device_id,
                stream=stream,
            )

    def _publish_workspace_outputs(
        self,
        *,
        output_payloads: list[Json],
        seq: int | None,
        t0_mono_ns: int | None,
        t0_wall_ns: int | None,
        context_id: int | None,
        context_fields: dict[str, Any] | None,
        device_id: str,
        stream: str,
    ) -> None:
        for output in output_payloads:
            self._publish_output_update(
                output=output,
                seq=seq,
                t0_mono_ns=t0_mono_ns,
                t0_wall_ns=t0_wall_ns,
                context_id=context_id,
                context_fields=context_fields,
                device_id=device_id,
                stream=stream,
            )

    def _handle_chunk_ready(self, msg: Json) -> None:
        prepared = self._prepare_chunk_ready(msg)
        if prepared is None:
            return
        device_id, stream, key, workspace_ids, reader, last_seq = prepared
        msg_seq, context_id, context_fields = self._extract_chunk_message_context(
            msg=msg,
            key=key,
        )
        events = self._load_chunk_events(
            key=key,
            reader=reader,
            last_seq=last_seq,
            msg_seq=msg_seq,
        )
        if events is None:
            return
        if not events:
            return
        current_context_id, current_context_fields = self._stream_context.get(
            key, (None, None)
        )
        if current_context_fields is not None:
            current_context_fields = dict(current_context_fields)

        latest_seq, current_context_id, current_context_fields = (
            self._process_chunk_events(
            key=key,
            workspace_ids=workspace_ids,
            events=events,
            msg_seq=msg_seq,
            msg_context_id=context_id,
            msg_context_fields=context_fields,
            current_context_id=current_context_id,
            current_context_fields=current_context_fields,
            device_id=device_id,
            stream=stream,
            initial_latest_seq=last_seq,
        )
        )

        self._store_chunk_stream_context(
            key=key,
            latest_seq=latest_seq,
            current_context_id=current_context_id,
            current_context_fields=current_context_fields,
        )

    def _prepare_chunk_ready(
        self,
        msg: Json,
    ) -> (
        tuple[
        str,
        str,
        tuple[str, str],
        set[str],
        ShmRingReader,
        int,
        ]
        | None
    ):
        parsed = self._normalize_chunk_payload(msg)
        if parsed is None:
            return None
        device_id, stream, shm_name = parsed
        key = (device_id, stream)
        workspace_ids = self._stream_to_workspaces.get(key)
        if not workspace_ids:
            return None
        try:
            seq_range = parse_chunk_sequence_range(msg)
        except ValueError:
            return None
        msg_seq = None if seq_range is None else seq_range.final_seq
        first_seq = None if seq_range is None else seq_range.first_seq
        reader = self._ensure_reader(
            key,
            shm_name,
            initial_seq=first_seq if first_seq is not None else msg_seq,
        )
        if reader is None:
            return None
        try:
            parse_chunk_sequence_range(
                msg,
                max_batch_count=reader.layout.slot_count,
            )
        except ValueError:
            self._reset_chunk_reader_state(key=key, reader=reader)
            return None
        last_seq = int(self._last_seq.get(key, 0))
        return device_id, stream, key, workspace_ids, reader, last_seq

    def _extract_chunk_message_context(
        self,
        *,
        msg: Json,
        key: tuple[str, str],
    ) -> tuple[int | None, int | None, dict[str, Any] | None]:
        seq_range = parse_chunk_sequence_range(msg)
        msg_seq = None if seq_range is None else seq_range.final_seq
        context_id = _normalize_int(msg.get("context_id"))
        context_fields_raw = msg.get("context_fields")
        context_fields = (
            dict(context_fields_raw) if isinstance(context_fields_raw, dict) else None
        )
        if seq_range is not None:
            for seq in range(seq_range.first_seq, seq_range.final_seq + 1):
                self._remember_context_for_seq(
                    key=key,
                    seq=seq,
                    context_id=context_id,
                    context_fields=context_fields,
                )
        return msg_seq, context_id, context_fields

    def _load_chunk_events(
        self,
        *,
        key: tuple[str, str],
        reader: ShmRingReader,
        last_seq: int,
        msg_seq: int | None,
    ) -> list[Json] | None:
        try:
            events_all = reader.read_events(last_seq)
        except Exception:
            self._reset_chunk_reader_state(key=key, reader=reader)
            return None
        if not events_all:
            return []
        events = self._filter_chunk_events_for_message(
            events_all=events_all,
            msg_seq=msg_seq,
        )
        if not events:
            self._prune_context_cache(key=key, last_seq=last_seq)
            return []
        return events

    def _reset_chunk_reader_state(
        self,
        *,
        key: tuple[str, str],
        reader: ShmRingReader,
    ) -> None:
        try:
            reader.close()
        except Exception:
            pass
        self._readers.pop(key, None)
        self._last_seq.pop(key, None)
        self._stream_context.pop(key, None)
        self._context_by_seq.pop(key, None)

    def _store_chunk_stream_context(
        self,
        *,
        key: tuple[str, str],
        latest_seq: int,
        current_context_id: int | None,
        current_context_fields: dict[str, Any] | None,
    ) -> None:
        self._last_seq[key] = latest_seq
        self._prune_context_cache(key=key, last_seq=latest_seq)
        if current_context_id is None and current_context_fields is None:
            self._stream_context.pop(key, None)
            return
        self._stream_context[key] = (
            int(current_context_id) if current_context_id is not None else None,
            dict(current_context_fields)
            if isinstance(current_context_fields, dict)
            else None,
        )

    def _drain_sub(self) -> int:
        processed = 0
        max_events = max(1, int(self._max_events_per_cycle))
        while True:
            if processed >= max_events:
                break
            try:
                topic_b, payload_b = self._sub.recv_multipart(flags=zmq.NOBLOCK)
            except zmq.Again:
                break
            except Exception:
                break
            processed += 1
            topic = topic_b.decode("utf-8", errors="replace")
            payload = safe_json_loads(payload_b)
            if not isinstance(payload, dict):
                continue
            if topic == "manager.chunk_ready":
                self._handle_chunk_ready(payload)
                continue
            if topic == "manager.telemetry_update":
                self._ingest_telemetry_update(payload)
        return processed

    def _reset_workspace_states(self, workspace: WorkspaceRuntime) -> None:
        for node_id, state in list(workspace.node_state.items()):
            if isinstance(state, BinStatsState):
                state.reset()
                continue
            if isinstance(state, BinRatioStatsState):
                state.reset()
                continue
            if isinstance(state, Bin2DStatsState):
                state.reset()
                continue
            if isinstance(state, TraceRollingMeanState):
                state.reset()
                continue
            if isinstance(state, TraceBlockAverageState):
                state.reset()
                continue
            if isinstance(state, FitCurve1DState):
                state.reset()
                continue
            workspace.node_state.pop(node_id, None)

    def _reset_workspace_node_state(
        self, workspace: WorkspaceRuntime, node_id: str
    ) -> bool:
        state = workspace.node_state.get(node_id)
        if isinstance(state, BinStatsState):
            state.reset()
            return True
        if isinstance(state, BinRatioStatsState):
            state.reset()
            return True
        if isinstance(state, Bin2DStatsState):
            state.reset()
            return True
        if isinstance(state, TraceRollingMeanState):
            state.reset()
            return True
        if isinstance(state, TraceBlockAverageState):
            state.reset()
            return True
        if isinstance(state, FitCurve1DState):
            state.reset()
            return True
        return False

    def _status_payload(self) -> Json:
        return {
            "workspace_count": len(self._workspaces),
            "stream_count": len(self._stream_to_workspaces),
            "processed_updates": int(self._processed_updates),
            "dropped_updates": int(self._dropped_updates),
            "workspace_store": self._workspace_store_status_payload(),
            "workspaces": [
                self._workspace_summary(self._workspaces[key])
                for key in sorted(self._workspaces.keys())
            ],
        }

    def _handle_workspace_put(self, params: Json) -> Json:
        payload = (
            params.get("workspace")
            if isinstance(params.get("workspace"), dict)
            else params
        )
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "error": {
                    "code": "invalid_params",
                    "message": "workspace payload must be object",
                },
            }
        expected_raw = params.get("expected_revision")
        expected_revision: int | None = None
        if expected_raw is not None:
            expected_revision = _normalize_int(expected_raw)
            if expected_revision is None or expected_revision < 0:
                return {
                    "ok": False,
                    "error": {
                        "code": "invalid_params",
                        "message": "expected_revision must be a non-negative integer",
                    },
                }
        runtime, reset_node_ids = self._put_workspace_from_config(
            dict(payload),
            expected_revision=expected_revision,
            mark_dirty=True,
            publish=True,
        )
        return {
            "ok": True,
            "result": {
                "workspace": self._workspace_summary(runtime),
                "raw": runtime.raw_config,
                # Stateful nodes that lost their accumulator in this apply.
                # Not part of the workspace summary: it describes a single
                # transition, not the workspace, and `workspace.list` would
                # have nothing meaningful to put here.
                "state_reset_node_ids": list(reset_node_ids),
            },
        }

    def _handle_workspace_validate(self, params: Json) -> Json:
        payload = (
            params.get("workspace")
            if isinstance(params.get("workspace"), dict)
            else params
        )
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "error": {
                    "code": "invalid_params",
                    "message": "workspace payload must be object",
                },
            }
        compiled = compile_workspace_graph(dict(payload))
        return {
            "ok": True,
            "result": {
                "workspace_id": compiled.workspace_id,
                "stream": {
                    "device_id": compiled.stream_key[0],
                    "stream": compiled.stream_key[1],
                },
                "node_count": len(compiled.nodes),
                "node_output_types": dict(compiled.node_output_types),
                "outputs": [
                    {
                        "output_id": out.output_id,
                        "node_id": out.node_id,
                        "kind": out.kind,
                    }
                    for out in compiled.outputs
                ],
            },
        }

    def _stream_analysis_capability_members(self) -> list[Any]:
        members = [
            method(
                "stream_analysis.status",
                params=None,
                doc="Get stream-analysis runtime status.",
            ),
            method(
                "stream_analysis.operators",
                params=None,
                doc="List available DAG operators.",
            ),
            method(
                "stream_analysis.stream_axis.refresh",
                params=None,
                doc="Re-resolve every workspace's stream x axis from the device.",
            ),
            method(
                "stream_analysis.workspace.list", params=None, doc="List workspaces."
            ),
            method(
                "stream_analysis.workspace.get",
                params=[
                    param(
                        "workspace_id",
                        required=True,
                        default=None,
                        annotation="str",
                    )
                ],
                doc="Get workspace config and summary.",
            ),
            method(
                "stream_analysis.workspace.snapshot",
                params=[
                    param(
                        "workspace_id", required=True, default=None, annotation="str"
                    ),
                    param(
                        "kinds",
                        required=False,
                        default=None,
                        annotation="list[str]|str",
                    ),
                    param(
                        "output_ids",
                        required=False,
                        default=None,
                        annotation="list[str]|str",
                    ),
                    param(
                        "max_trace_points",
                        required=False,
                        default=None,
                        annotation="int",
                    ),
                ],
                doc="Get latest published outputs for a workspace (latest-state snapshot).",
            ),
            method(
                "stream_analysis.workspace.put",
                params=[
                    param(
                        "workspace",
                        required=True,
                        default=None,
                        annotation="dict",
                    )
                ],
                doc="Create/update workspace graph.",
            ),
            method(
                "stream_analysis.workspace.validate",
                params=[
                    param(
                        "workspace",
                        required=True,
                        default=None,
                        annotation="dict",
                    )
                ],
                doc="Validate workspace graph without activating it.",
            ),
            method(
                "stream_analysis.workspace.delete",
                params=[
                    param(
                        "workspace_id",
                        required=True,
                        default=None,
                        annotation="str",
                    )
                ],
                doc="Delete a workspace.",
            ),
            method(
                "stream_analysis.workspace.reset",
                params=[
                    param(
                        "workspace_id", required=False, default=None, annotation="str"
                    ),
                    param("node_id", required=False, default=None, annotation="str"),
                ],
                doc="Reset workspace state (aggregates). If workspace_id omitted, reset all workspaces; if node_id provided, reset only that node in the workspace.",
            ),
            method(
                "stream_analysis.workspace.clear",
                params=None,
                doc="Delete all workspaces.",
            ),
            method(
                "stream_analysis.workspace_store.status",
                params=None,
                doc="Get workspace-store persistence status.",
            ),
            method(
                "stream_analysis.workspace_store.save",
                params=[
                    param("path", required=False, default=None, annotation="str"),
                ],
                doc="Save all workspaces to the configured workspace store YAML path.",
            ),
            method(
                "stream_analysis.workspace_store.reload",
                params=[
                    param("path", required=False, default=None, annotation="str"),
                ],
                doc="Reload all workspaces from workspace store YAML path.",
            ),
        ]
        return self._with_common_capabilities(members)

    def _rpc_stream_analysis_capabilities(self, req: Json) -> Json:
        return self.rpc_ok(
            req, result=capabilities_payload(self._stream_analysis_capability_members())
        )

    def _rpc_stream_analysis_status(self, req: Json) -> Json:
        return self.rpc_ok(req, result=self._status_payload())

    def _rpc_stream_analysis_operators(self, req: Json) -> Json:
        return self.rpc_ok(req, result={"operators": operator_catalog_payload()})

    def _rpc_stream_analysis_stream_axis_refresh(self, req: Json) -> Json:
        return self.rpc_ok(req, result={"axes": self._refresh_stream_axes()})

    def _rpc_stream_analysis_workspace_list(self, req: Json) -> Json:
        return self.rpc_ok(
            req,
            result={
                "workspaces": [
                    self._workspace_summary(self._workspaces[key])
                    for key in sorted(self._workspaces.keys())
                ]
            },
        )

    def _rpc_stream_analysis_workspace_store_status(self, req: Json) -> Json:
        return self.rpc_ok(req, result=self._workspace_store_status_payload())

    def _rpc_stream_analysis_workspace_get(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        workspace_id = _normalize_id(params.get("workspace_id"))
        if workspace_id is None:
            return self.rpc_invalid_params(req, message="workspace_id is required")
        workspace = self._workspaces.get(workspace_id)
        if workspace is None:
            return self.rpc_err(req, code="unknown_workspace")
        return self.rpc_ok(
            req,
            result={
                "workspace": self._workspace_summary(workspace),
                "raw": workspace.raw_config,
            },
        )

    def _rpc_stream_analysis_workspace_snapshot(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        try:
            snapshot = self._workspace_snapshot_payload(params)
        except ValueError as exc:
            return self.rpc_invalid_params(req, message=str(exc))
        except KeyError:
            return self.rpc_err(req, code="unknown_workspace")
        return self.rpc_ok(req, result=snapshot)

    def _rpc_stream_analysis_workspace_validate(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        result = self._handle_workspace_validate(params)
        if not result.get("ok"):
            return self.rpc_err(
                req,
                code=str(
                    (result.get("error") or {}).get("code") or "validation_failed"
                ),
                message=(result.get("error") or {}).get("message"),
            )
        return self.rpc_ok(req, result=result.get("result"))

    def _rpc_stream_analysis_workspace_put(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        result = self._handle_workspace_put(params)
        if not result.get("ok"):
            return self.rpc_err(
                req,
                code=str((result.get("error") or {}).get("code") or "put_failed"),
                message=(result.get("error") or {}).get("message"),
            )
        return self.rpc_ok(req, result=result.get("result"))

    def _rpc_stream_analysis_workspace_delete(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        workspace_id = _normalize_id(params.get("workspace_id"))
        if workspace_id is None:
            return self.rpc_invalid_params(req, message="workspace_id is required")
        expected_raw = params.get("expected_revision")
        expected_revision: int | None = None
        if expected_raw is not None:
            expected_revision = _normalize_int(expected_raw)
            if expected_revision is None or expected_revision < 0:
                return self.rpc_invalid_params(
                    req,
                    message="expected_revision must be a non-negative integer",
                )
        removed = self._delete_workspace(
            workspace_id,
            expected_revision=expected_revision,
            mark_dirty=True,
            publish=True,
        )
        if not removed:
            return self.rpc_err(req, code="unknown_workspace")
        return self.rpc_ok(req, result={"workspace_id": workspace_id, "deleted": True})

    def _rpc_stream_analysis_workspace_reset(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        workspace_id = _normalize_id(params.get("workspace_id"))
        node_id = _normalize_id(params.get("node_id"))
        if workspace_id is None:
            if node_id is not None:
                return self.rpc_invalid_params(
                    req, message="node_id requires workspace_id"
                )
            for workspace_runtime in self._workspaces.values():
                self._reset_workspace_states(workspace_runtime)
            self._latest_output_payloads.clear()
            return self.rpc_ok(
                req, result={"reset": "all", "count": len(self._workspaces)}
            )
        workspace = self._workspaces.get(workspace_id)
        if workspace is None:
            return self.rpc_err(req, code="unknown_workspace")
        if node_id is not None:
            ok = self._reset_workspace_node_state(workspace, node_id)
            if not ok:
                return self.rpc_err(req, code="unknown_or_non_stateful_node")
            self._clear_workspace_snapshot_outputs(workspace_id, node_id=node_id)
            return self.rpc_ok(req, result={"reset": workspace_id, "node_id": node_id})
        self._reset_workspace_states(workspace)
        self._clear_workspace_snapshot_outputs(workspace_id)
        return self.rpc_ok(req, result={"reset": workspace_id})

    def _rpc_stream_analysis_workspace_clear(self, req: Json) -> Json:
        removed = self._clear_workspaces(mark_dirty=True, publish=True)
        return self.rpc_ok(req, result={"removed": removed})

    def _rpc_stream_analysis_workspace_store_save(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        saved = self._save_workspace_store(path_override=params.get("path"))
        return self.rpc_ok(
            req,
            result={**saved, "status": self._workspace_store_status_payload()},
        )

    def _rpc_stream_analysis_workspace_store_reload(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req, message="params must be a dict")
        override = self._normalize_workspace_store_path(params.get("path"))
        if override is not None:
            self._workspace_store_path = override
        reloaded = self._reload_workspace_store(strict_missing=True)
        return self.rpc_ok(
            req,
            result={**reloaded, "status": self._workspace_store_status_payload()},
        )

    def _build_rpc_registry(self) -> RpcDispatchRegistry:
        handlers = {
            "process.capabilities": self._rpc_stream_analysis_capabilities,
            "stream_analysis.status": self._rpc_stream_analysis_status,
            "stream_analysis.operators": self._rpc_stream_analysis_operators,
            "stream_analysis.stream_axis.refresh": (
                self._rpc_stream_analysis_stream_axis_refresh
            ),
            "stream_analysis.workspace.list": self._rpc_stream_analysis_workspace_list,
            "stream_analysis.workspace_store.status": self._rpc_stream_analysis_workspace_store_status,
            "stream_analysis.workspace.get": self._rpc_stream_analysis_workspace_get,
            "stream_analysis.workspace.snapshot": self._rpc_stream_analysis_workspace_snapshot,
            "stream_analysis.workspace.validate": self._rpc_stream_analysis_workspace_validate,
            "stream_analysis.workspace.put": self._rpc_stream_analysis_workspace_put,
            "stream_analysis.workspace.delete": self._rpc_stream_analysis_workspace_delete,
            "stream_analysis.workspace.reset": self._rpc_stream_analysis_workspace_reset,
            "stream_analysis.workspace.clear": self._rpc_stream_analysis_workspace_clear,
            "stream_analysis.workspace_store.save": self._rpc_stream_analysis_workspace_store_save,
            "stream_analysis.workspace_store.reload": self._rpc_stream_analysis_workspace_store_reload,
        }
        return RpcDispatchRegistry(
            handlers=handlers,
            aliases={
                "stream_analysis.get_status": "stream_analysis.status",
                "stream_analysis.workspace.upsert": "stream_analysis.workspace.put",
                "stream_analysis.workspace.remove": "stream_analysis.workspace.delete",
                "stream_analysis.workspace_store.persist": "stream_analysis.workspace_store.save",
                "stream_analysis.workspace_store.load": "stream_analysis.workspace_store.reload",
            },
        )

    def _dispatch_rpc_with_error_mapping(self, req: Json, params: Any) -> Json | None:
        try:
            return self._rpc_registry.dispatch(req)
        except WorkspaceRevisionConflict as exc:
            return {
                "request_id": req.get("request_id"),
                "ok": False,
                "error": {
                    "code": "revision_conflict",
                    "message": str(exc),
                    "details": {
                        "workspace_id": exc.workspace_id,
                        "expected_revision": exc.expected_revision,
                        "current_revision": exc.current_revision,
                    },
                },
            }
        except Exception as exc:
            workspace_id = (
                _normalize_id(params.get("workspace_id"))
                if isinstance(params, dict)
                else None
            )
            if isinstance(exc, FileNotFoundError):
                return self.rpc_err(
                    req,
                    code="workspace_store_not_found",
                    message=str(exc),
                )
            if isinstance(exc, ValueError) and "workspace_store_path" in str(exc):
                return self.rpc_err(
                    req,
                    code="workspace_store_not_configured",
                    message=str(exc),
                )
            self._publish_error(
                workspace_id=workspace_id,
                code="rpc_error",
                message=str(exc),
            )
            return self.rpc_err(req, code="rpc_error", message=str(exc))

    def _handle_rpc(self, req: Json) -> Json:
        common = self._handle_common_rpc(req)
        if common is not None:
            return common

        if not hasattr(self, "_rpc_registry"):
            self._rpc_registry = self._build_rpc_registry()
        req = self._rpc_registry.canonicalize_request(req)

        params = req.get("params", {})
        if params is None:
            params = {}

        dispatched = self._dispatch_rpc_with_error_mapping(req, params)
        if dispatched is not None:
            return dispatched
        return self.rpc_unknown(req)

    def _handle_rpc_legacy(self, req: Json) -> Json:
        return self.rpc_unknown(req)

    def run(self) -> None:
        self._stop_evt.clear()
        try:
            while not self._stop_evt.is_set():
                events = self._poll_and_drain(200)
                if events.get(self._sub) == zmq.POLLIN:
                    self._drain_sub()
                now = time.monotonic()
                if now >= self._stream_axis_next_refresh:
                    self._refresh_active_stream_axes()
                    self._stream_axis_next_refresh = (
                        now + self._stream_axis_refresh_period_s()
                    )
        finally:
            self.close()

    def close(self) -> None:
        for key in list(self._trace_writers.keys()):
            self._drop_trace_writer(key)
        self._trace_writers.clear()
        self._hist_last_emit_mono.clear()
        self._trace_last_emit_mono.clear()
        for reader in list(self._readers.values()):
            try:
                reader.close()
            except Exception:
                pass
        self._readers.clear()
        self._last_seq.clear()
        self._stream_context.clear()
        self._context_by_seq.clear()
        self._telemetry_history.clear()
        self._latest_output_payloads.clear()

        try:
            self._sub.setsockopt(zmq.LINGER, 0)
            self._sub.close(0)
        except Exception:
            pass

        super().close()


def main(argv: list[str] | None = None) -> None:
    ns = _parse_args(argv)
    proc = StreamAnalysisProcess(
        manager_rpc=ns.manager_rpc,
        manager_pub=ns.manager_pub,
        process_id=ns.process_id,
        rpc_timeout_ms=ns.rpc_timeout_ms,
        heartbeat_endpoint=ns.heartbeat_endpoint,
        process_data_endpoint=ns.process_data_endpoint,
        heartbeat_period_s=ns.heartbeat_period_s,
        max_payload_points=ns.max_payload_points,
        max_events_per_cycle=ns.max_events_per_cycle,
        max_hist_output_hz=ns.max_hist_output_hz,
        max_trace_output_hz=ns.max_trace_output_hz,
        rcvhwm=ns.rcvhwm,
        workspace_store_path=ns.workspace_store_path,
    )
    proc.run()


if __name__ == "__main__":
    main()
