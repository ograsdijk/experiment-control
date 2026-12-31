from __future__ import annotations

import argparse
import difflib
import json
import re
import queue
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml
import zmq

from ..capabilities import capabilities_payload, method, param
from ..contracts.context_fields import SEQUENCER_RUN_ID_FIELD
from ..manager_client import ManagerClient
from ..processes.process_base import ManagedProcessBase
from ..utils.cli_args import (
    add_heartbeat_args,
    add_manager_args,
    add_process_id_arg,
    add_rpc_timeout_arg,
)
from ..utils.logging_levels import normalize_log_severity as normalize_log_level
from ..utils.rpc_dispatch import RpcDispatchRegistry
from ..utils.yaml_helpers import load_yaml_text
from ..utils.zmq_helpers import safe_json_loads
from ..utils.zmq_wakeup import PollWakeup
from .ast import (
    AdaptiveStep,
    AssignStep,
    AtomicStep,
    CallStep,
    ForStep,
    IfStep,
    ParallelStep,
    PauseStep,
    RepeatStep,
    SequenceSpec,
    SetContextStep,
    SetStep,
    SleepStep,
    Step,
    TryStep,
    UseStep,
    WaitUntilStep,
    WhileStep,
    parse_sequence,
)
from .condition_validation import has_error_diagnostics, validate_sequence_conditions
from .eval import render_templates, to_attrdict
from .library import SequenceLibrary, SequenceLibraryEntry
from .ranges import generate_from_gen
from .runtime import (
    ParallelBranchPlan,
    ParallelBranchResult,
    SequencerRuntime,
    parallel_branch_operations,
    parallel_step_output_names,
    run_parallel_branch,
)
from .source_info import build_step_source_info
from .var_resolution import (
    contains_template,
    evaluate_expressions,
    formula_text,
    json_safe,
    resolve_vars,
    unresolved_vars,
)

Json = dict[str, Any]
_EXTERNAL_FAULT_SEVERITIES = {"warning", "error", "critical"}
_DEFAULT_PROGRESS_EVENT_PERIOD_S = 0.3
_STREAM_CONTEXT_SET_RETRY_DEADLINE_S = 6.0
_STREAM_CONTEXT_SET_INITIAL_BACKOFF_S = 0.05
_STREAM_CONTEXT_SET_MAX_BACKOFF_S = 0.5
_STREAM_CONTEXT_SET_TRANSIENT_ERRORS = (
    "timeout",
    "temporarily unavailable",
    "resource temporarily unavailable",
    "would block",
    "again",
    "busy",
    "restarting",
    "not connected",
    "disconnected",
)
# Bounds the worker pool used to dispatch a set_context step's per-stream
# RPCs concurrently (F8): one slot for the shared hdf.streams.expect call
# plus one per stream, generously sized so a step rarely queues.
_SET_CONTEXT_DISPATCH_MAX_WORKERS = 16
# Safety-net wall-clock bound for an entire set_context dispatch (F8). Each
# individual `_set_stream_context` call already bounds itself with
# `_STREAM_CONTEXT_SET_RETRY_DEADLINE_S`, but that only starts counting once
# a call actually begins running; a call still queued behind a saturated
# pool (e.g. a step targeting more streams than there are worker slots)
# accrues wait time nothing else bounds. This deadline covers the dispatch
# as a whole -- queued-but-not-yet-started calls included -- with a small
# buffer over the per-call deadline for expect + queueing overhead.
_SET_CONTEXT_DISPATCH_DEADLINE_S = _STREAM_CONTEXT_SET_RETRY_DEADLINE_S + 2.0
_PARALLEL_MAX_WORKERS = 8


def _bucketed(value: Any, step: float) -> Any:
    # The ETA counts down continuously during sleeps and waits; bucket it
    # (and the time percent) in the progress-event change signature so a
    # long sleep doesn't publish an event every throttle period.
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value) / step)
    return value


def _effective_context_columns(
    declared: dict[str, str] | None,
) -> dict[str, str] | None:
    """Context-column schema advertised to the HDF writer for a loaded spec.

    An explicit schema gains the runtime-injected `sequencer_run_id` column.
    No schema (None or an empty dict) stays None so the writer keeps
    inferring columns from the actual context fields.
    """
    if not declared:
        return None
    effective = dict(declared)
    effective[SEQUENCER_RUN_ID_FIELD] = "int64"
    return effective


def _nested_step_lists(step: Step) -> tuple[list[Step], ...]:
    if isinstance(step, (ForStep, RepeatStep, WhileStep, AtomicStep, AdaptiveStep)):
        return (step.body,)
    if isinstance(step, IfStep):
        return (step.then_steps, step.else_steps or [])
    if isinstance(step, TryStep):
        return (step.body, step.finally_steps)
    return ()


def _steps_contain_parallel(steps: list[Step]) -> bool:
    return any(
        isinstance(step, ParallelStep)
        or any(_steps_contain_parallel(children) for children in _nested_step_lists(step))
        for step in steps
        if not getattr(step, "disabled", False)
    )


@dataclass
class _SetContextCallHandle:
    """One in-flight (or completed) RPC dispatched for a set_context step.

    `future` is `None` until the call has actually been submitted to the
    executor. `context_set` calls are only submitted once the shared
    `expect` call (if any) has completed successfully -- see the ordering
    note on `_begin_set_context` -- so a `context_set` handle can sit with
    `future is None` for a while after the dispatch begins.
    """

    kind: str  # "expect" or "context_set"
    device_id: str
    stream: str
    future: "Future[None] | None" = None


@dataclass
class _SetContextDispatch:
    """Tracks the concurrent RPC fan-out for a single set_context step.

    Created by `_begin_set_context` and polled tick-by-tick by
    `_poll_set_context` (via `SequencerRuntime`) until every call has
    acknowledged, so the step stays non-advancing until all streams are
    done -- matching the previous blocking implementation's invariant
    without blocking the sequencer's tick loop while a retry backoff is
    pending on any individual stream.

    `deadline` is a wall-clock (`time.monotonic()`) safety net covering the
    dispatch as a whole, including calls still queued behind a saturated
    pool; see `_SET_CONTEXT_DISPATCH_DEADLINE_S`.
    """

    calls: list[_SetContextCallHandle] = field(default_factory=list)
    deadline: float = 0.0

    def cancel(self) -> None:
        """Best-effort abort (F8): called when the owning step is abandoned
        (stop/pause/fail/timeout) before the dispatch finished. Cancels any
        call that hasn't started running yet. Futures already executing
        `_set_stream_context`'s retry loop can't be forcibly interrupted --
        `concurrent.futures` has no thread-kill primitive -- so those keep
        running in the background to their own completion/deadline; this at
        least stops *queued* work from starting after the step is gone.
        """
        for call in self.calls:
            if call.future is not None:
                call.future.cancel()


@dataclass
class _ParallelDispatch:
    futures: list[tuple[ParallelBranchPlan, Future[ParallelBranchResult]]]

    def cancel(self) -> None:
        for _plan, future in self.futures:
            future.cancel()


class _ParallelWorkerPool:
    """Fixed workers with one persistent, thread-affine client each."""

    def __init__(
        self,
        *,
        worker_count: int,
        client_factory: Callable[[], ManagerClient],
        execute: Callable[
            [ParallelBranchPlan, ManagerClient], ParallelBranchResult
        ],
    ) -> None:
        self._client_factory = client_factory
        self._execute = execute
        self._queue: queue.Queue[
            tuple[ParallelBranchPlan, Future[ParallelBranchResult]] | None
        ] = queue.Queue()
        self._threads = [
            threading.Thread(
                target=self._worker,
                name=f"sequencer-parallel-{index}",
                daemon=True,
            )
            for index in range(worker_count)
        ]
        for thread in self._threads:
            thread.start()

    def submit(self, plan: ParallelBranchPlan) -> Future[ParallelBranchResult]:
        future: Future[ParallelBranchResult] = Future()
        self._queue.put((plan, future))
        return future

    def close(self) -> None:
        for _thread in self._threads:
            self._queue.put(None)
        for thread in self._threads:
            thread.join()

    def _worker(self) -> None:
        client: ManagerClient | None = None
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    return
                plan, future = item
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    if client is None:
                        client = self._client_factory()
                    future.set_result(self._execute(plan, client))
                except BaseException as exc:
                    future.set_exception(exc)
        finally:
            if client is not None:
                client.close()


_DRIVER_BUILTIN_ACTIONS = {
    "capabilities",
    "refresh_capabilities",
    "get",
    "set",
    "status",
    "collect_run_metadata",
    "connect_device",
    "disconnect_device",
    "stream.context.set",
    "stream.context.clear",
}


# Body containers per step kind, used to map a preflight diagnostic `path`
# (e.g. `steps[0].for.do[1]`) back to a source line.
_STEP_BODY_CONTAINERS: dict[str, tuple[str, ...]] = {
    "for": ("do",),
    "repeat": ("do",),
    "while": ("do",),
    "if": ("then", "else"),
    "atomic": ("do",),
    "parallel": ("do",),
    "adaptive": ("do",),
    "use": ("do",),
    "try": ("do", "finally"),
}


def _yaml_mapping_get(node: Any, key: str) -> Any:
    if not isinstance(node, yaml.MappingNode):
        return None
    for key_node, value_node in node.value:
        if isinstance(key_node, yaml.ScalarNode) and key_node.value == key:
            return value_node
    return None


def _walk_step_lines(seq_node: Any, path: str, line_map: dict[str, int]) -> None:
    if not isinstance(seq_node, yaml.SequenceNode):
        return
    for index, item in enumerate(seq_node.value):
        step_path = f"{path}[{index}]"
        line_map[step_path] = int(item.start_mark.line) + 1
        if not isinstance(item, yaml.MappingNode):
            continue
        for key_node, value_node in item.value:
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            containers = _STEP_BODY_CONTAINERS.get(str(key_node.value))
            if not containers:
                continue
            for container in containers:
                child = _yaml_mapping_get(value_node, container)
                if child is not None:
                    _walk_step_lines(
                        child, f"{step_path}.{key_node.value}.{container}", line_map
                    )


def _line_for_path(line_map: dict[str, int], path: str) -> int | None:
    """Line of `path`, or of its closest enclosing step."""
    best: int | None = None
    best_len = -1
    for key, line in line_map.items():
        if (path == key or path.startswith((f"{key}.", f"{key}["))) and len(key) > best_len:
            best, best_len = line, len(key)
    return best


def _build_step_line_map(text: str | None, spec: Any = None) -> dict[str, int]:
    """Map preflight step paths -> 1-based source line, from a line-tracking
    YAML parse, so reachability diagnostics can point at the offending step.

    Paths follow the parsed spec. With `requires.watchdog_ids` the parser wraps
    the whole sequence in a generated try (enable each watchdog, the steps,
    disable in finally), so source `steps[i]` becomes
    `steps[0].try.do[n + i]`; without remapping every diagnostic resolved to
    the same line. The generated steps point at the `requires:` line."""
    if not text:
        return {}
    try:
        root = yaml.compose(text)
    except Exception:
        return {}
    line_map: dict[str, int] = {}
    steps_node = _yaml_mapping_get(root, "steps") if root is not None else None
    if steps_node is not None:
        _walk_step_lines(steps_node, "steps", line_map)
    watchdog_ids = list(getattr(spec, "watchdog_ids", None) or [])
    if not watchdog_ids:
        return line_map
    return _remap_for_watchdog_gate(line_map, root, len(watchdog_ids))


def _remap_for_watchdog_gate(
    line_map: dict[str, int], root: Any, offset: int
) -> dict[str, int]:
    """Source step paths -> paths inside the generated watchdog-gate try."""
    remapped: dict[str, int] = {}
    for key, line in line_map.items():
        match = re.match(r"^steps\[(\d+)\](.*)$", key)
        if match is None:
            continue
        index = int(match.group(1)) + offset
        remapped[f"steps[0].try.do[{index}]{match.group(2)}"] = line
    requires_node = None
    if isinstance(root, yaml.MappingNode):
        for key_node, _value in root.value:
            if isinstance(key_node, yaml.ScalarNode) and key_node.value == "requires":
                requires_node = key_node
    gate_line = (
        int(requires_node.start_mark.line) + 1
        if requires_node is not None
        else min(line_map.values(), default=None)
    )
    if gate_line is not None:
        remapped["steps[0]"] = gate_line
        for index in range(offset):
            remapped[f"steps[0].try.do[{index}]"] = gate_line
            remapped[f"steps[0].try.finally[{index}]"] = gate_line
    return remapped

def _device_start_problem(
    device_id: str, status_by_device: dict[str, dict[str, Any]]
) -> str | None:
    """Why `device_id` blocks a sequence start (unknown id, or its state and
    last error), or None when it is online."""
    item = status_by_device.get(device_id)
    if item is None:
        close = difflib.get_close_matches(
            device_id, sorted(status_by_device), n=3, cutoff=0.6
        )
        hint = " (did you mean " + ", ".join(repr(c) for c in close) + "?)" if close else ""
        return f"{device_id} (not configured{hint})"
    liveness = str(item.get("liveness", "")) or "UNKNOWN"
    device_state = str(item.get("device_state", "") or "")
    if liveness == "ONLINE" and device_state not in {"DEGRADED", "DISCONNECTED"}:
        return None
    states = [liveness]
    if device_state and device_state != liveness:
        states.append(device_state)
    text = f"{device_id} (configured but {'/'.join(states)}"
    last_error = item.get("last_error")
    if last_error:
        text += f"; last error: {last_error}"
    return text + ")"


def _normalize_log_severity(raw: Any) -> str:
    return normalize_log_level(raw, default="info")


def _should_trigger_external_sequencer_fault(entry: Json) -> tuple[bool, str | None]:
    if not isinstance(entry, dict):
        return False, None
    severity = _normalize_log_severity(entry.get("severity"))
    if severity not in _EXTERNAL_FAULT_SEVERITIES:
        return False, None

    source_kind = str(entry.get("source_kind", "") or "").strip().lower()
    source_id = str(entry.get("source_id", "") or "").strip()
    process_id = str(entry.get("process_id", "") or "").strip()
    topic = str(entry.get("topic", "") or "").strip()
    message = str(entry.get("message", "") or "").strip()

    if source_kind == "driver":
        target = source_id or str(entry.get("device_id", "") or "").strip() or "driver"
    elif source_kind == "process" and (
        source_id == "hdf_writer" or process_id == "hdf_writer"
    ):
        target = "hdf_writer"
    else:
        return False, None

    detail = message or topic or "external fault"
    return True, f"External fault from {source_kind}:{target}: {detail}"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser("experiment_control sequencer")
    add_manager_args(p)
    add_process_id_arg(p, default="sequencer")
    add_rpc_timeout_arg(p, default_ms=2000)
    add_heartbeat_args(p, default_period_s=1.0)
    return p.parse_args(argv)


class SequencerProcess(ManagedProcessBase):
    def __init__(
        self,
        *,
        manager_rpc: str,
        manager_pub: str,
        process_id: str,
        rpc_timeout_ms: int = 2000,
        autoload_path: str | None = None,
        sequence_library_path: str | None = None,
        autoload_sequence_id: str | None = None,
        library_description_policy: str = "warn",
        progress_event_period_s: float = _DEFAULT_PROGRESS_EVENT_PERIOD_S,
        heartbeat_endpoint: str | None = None,
        heartbeat_period_s: float = 1.0,
    ) -> None:
        super().__init__(
            process_id=process_id,
            heartbeat_endpoint=heartbeat_endpoint,
            heartbeat_period_s=heartbeat_period_s,
        )
        self._manager_rpc = manager_rpc
        self._manager_pub = manager_pub
        self._rpc_timeout_ms = int(rpc_timeout_ms)
        # Rung when a set_context or parallel call finishes, so run() goes on
        # at once instead of at its next recheck.
        self._wakeup = PollWakeup(self._ctx)
        # The dispatch pool below (F8) fans out per-stream set_context RPCs
        # onto worker threads that call `_call_device`/`_call_process`
        # concurrently with each other AND with the main loop thread (which
        # itself calls into the manager RPC socket via log flushing, RPC
        # handlers, and preflight). `ManagerClient.call()` is internally
        # thread-safe (guards its own socket round trip), so no additional
        # locking is needed here.
        self._context_executor = ThreadPoolExecutor(
            max_workers=_SET_CONTEXT_DISPATCH_MAX_WORKERS,
            thread_name_prefix="sequencer-set-context",
        )
        self._parallel_workers = _ParallelWorkerPool(
            worker_count=_PARALLEL_MAX_WORKERS,
            client_factory=self._new_parallel_client,
            execute=self._run_parallel_branch,
        )

        # Control plane (ROUTER)
        self._init_rpc_router()

        self._manager = self._init_manager_client(
            manager_rpc=self._manager_rpc,
            manager_pub=self._manager_pub,
            rpc_timeout_ms=self._rpc_timeout_ms,
            process_id=self._process_id,
            subscribe_telemetry=True,
        )
        self._log_sub = self._ctx.socket(zmq.SUB)
        self._log_sub.setsockopt(zmq.SUBSCRIBE, b"manager.log")
        self._log_sub.setsockopt(zmq.RCVTIMEO, 100)
        self._log_sub.setsockopt(zmq.LINGER, 0)
        self._log_sub.connect(self._manager_pub)
        self._analysis_sub = self._ctx.socket(zmq.SUB)
        self._analysis_sub.setsockopt(zmq.SUBSCRIBE, b"manager.stream_analysis.output")
        self._analysis_sub.setsockopt(zmq.RCVTIMEO, 100)
        self._analysis_sub.setsockopt(zmq.LINGER, 0)
        self._analysis_sub.connect(self._manager_pub)
        self._init_poller(
            extra=[
                (self._log_sub, zmq.POLLIN),
                (self._analysis_sub, zmq.POLLIN),
                (self._wakeup.socket, zmq.POLLIN),
            ]
        )

        self._runtime = SequencerRuntime(
            call_device=self._call_device,
            get_telemetry=self._get_telemetry,
            set_stream_context=self._set_stream_context,
            resolve_use=self._resolve_use_sequence_spec,
            call_process=self._call_process,
            get_process_telemetry=self._get_process_telemetry,
            expect_streams=self._expect_streams,
            begin_set_context=self._begin_set_context,
            poll_set_context=self._poll_set_context,
            begin_parallel=self._begin_parallel,
            poll_parallel=self._poll_parallel,
        )
        self._context_columns: dict[str, str] | None = None
        self._loaded_sequence_spec: SequenceSpec | None = None
        self._loaded_sequence_source: str | None = None
        self._loaded_sequence_source_kind: str | None = None
        self._loaded_sequence_text: str | None = None
        # Increments on every successful load into the runtime (any path), so
        # a client can tell whether its copy of the loaded text is current.
        self._loaded_revision: int = 0
        # run_id of the most recent successful start of the currently loaded
        # text (None until started). Lets the HDF writer tie a captured
        # loaded_yaml snapshot to the run it belongs to, even if a reload
        # races the (asynchronous) snapshot capture.
        self._loaded_sequence_run_id: int | None = None
        self._active_sequence_id: str | None = None
        self._sequence_library_path = (
            str(sequence_library_path).strip() if sequence_library_path else None
        )
        self._autoload_sequence_id = (
            str(autoload_sequence_id).strip() if autoload_sequence_id else None
        )
        self._library_description_policy = str(library_description_policy or "warn").strip()
        self._sequence_library: SequenceLibrary | None = None
        self._sequence_library_error: str | None = None
        self._sequence_library_warnings: list[str] = []
        try:
            period = float(progress_event_period_s)
        except Exception:
            period = _DEFAULT_PROGRESS_EVENT_PERIOD_S
        if not (period > 0.0):
            period = _DEFAULT_PROGRESS_EVENT_PERIOD_S
        self._progress_event_period_s = period
        self._last_progress_event_mono = 0.0
        self._last_progress_event_signature: tuple[Any, ...] | None = None
        self._autoload_error: str | None = None
        self._autoload_error_ts_wall: float | None = None
        self._autoload_error_source: str | None = None
        self._pending_log_payloads: deque[Json] = deque(maxlen=200)
        self._rpc_registry = self._build_rpc_registry()

        self._advertise_process_rpc()
        self._start_heartbeat_thread(state_provider=lambda: self._runtime.state)
        self._last_error_sent = False
        if self._sequence_library_path:
            self._load_sequence_library(initial=True)
            if self._autoload_sequence_id:
                self._try_autoload_sequence_id(self._autoload_sequence_id)
        if autoload_path and self._loaded_sequence_text is None:
            self._try_autoload_path(str(autoload_path))

    def close(self) -> None:
        try:
            self._parallel_workers.close()
        except Exception:
            pass
        try:
            self._context_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        # Calls still running may ring after this; that does nothing.
        self._wakeup.close()
        super().close()

    def _resolve_use_sequence_spec(self, sequence_id: str):
        if self._sequence_library is None:
            raise RuntimeError(
                f"use step {sequence_id!r} requires sequence_library_path to be configured"
            )
        return self._sequence_library.get_spec(sequence_id)

    def _set_loaded_sequence(
        self,
        *,
        spec: Any,
        text: str,
        source: str,
        source_kind: str,
        active_sequence_id: str | None,
    ) -> None:
        step_source_info = build_step_source_info(
            spec,
            source=source,
            line_map=_build_step_line_map(text, spec),
        )
        self._runtime.load(spec, step_source_info=step_source_info)
        self._loaded_revision += 1
        self._context_columns = _effective_context_columns(spec.context_columns)
        self._loaded_sequence_spec = spec
        self._loaded_sequence_source = source
        self._loaded_sequence_source_kind = source_kind
        self._loaded_sequence_text = text
        self._loaded_sequence_run_id = None
        self._active_sequence_id = active_sequence_id
        self._clear_autoload_error()
        self._last_progress_event_signature = None
        self._last_progress_event_mono = 0.0

    def _set_loaded_sequence_from_library_entry(
        self, entry: SequenceLibraryEntry
    ) -> None:
        self._set_loaded_sequence(
            spec=entry.spec,
            text=entry.text,
            source=entry.path,
            source_kind="library",
            active_sequence_id=entry.sequence_id,
        )

    def _loaded_sequence_snapshot(self) -> dict[str, Any] | None:
        if self._loaded_sequence_spec is None or self._loaded_sequence_text is None:
            return None
        return {
            "spec": self._loaded_sequence_spec,
            "text": self._loaded_sequence_text,
            "source": self._loaded_sequence_source or "",
            "source_kind": self._loaded_sequence_source_kind or "",
            "active_sequence_id": self._active_sequence_id,
            "run_id": self._loaded_sequence_run_id,
        }

    def _restore_loaded_sequence(self, snapshot: dict[str, Any] | None) -> None:
        if snapshot is None:
            return
        try:
            self._set_loaded_sequence(
                spec=snapshot["spec"],
                text=snapshot["text"],
                source=snapshot["source"],
                source_kind=snapshot["source_kind"],
                active_sequence_id=snapshot["active_sequence_id"],
            )
        except Exception as e:
            # The start's own error is what the caller gets.
            self._publish_log(
                severity="error",
                message=f"sequencer could not restore the previously loaded sequence: {e}",
            )
            return
        self._loaded_sequence_run_id = snapshot["run_id"]

    def _load_sequence_library(self, *, initial: bool = False) -> bool:
        if not self._sequence_library_path:
            self._sequence_library = None
            self._sequence_library_error = None
            self._sequence_library_warnings = []
            return False
        try:
            library = SequenceLibrary(
                manifest_path=self._sequence_library_path,
                description_policy=self._library_description_policy,
            )
            library.reload()
        except Exception as e:
            self._sequence_library_error = str(e)
            if initial:
                self._publish_log(
                    severity="error",
                    message=f"sequencer sequence library load failed: {e}",
                )
            return False
        self._sequence_library = library
        self._sequence_library_error = None
        self._sequence_library_warnings = list(library.warnings)
        for warning in self._sequence_library_warnings:
            self._publish_log(
                severity="warning",
                message=f"sequencer sequence library warning: {warning}",
            )
        return True

    def _try_autoload_sequence_id(self, sequence_id: str) -> None:
        seq_id = str(sequence_id or "").strip()
        if not seq_id:
            return
        if self._sequence_library is None:
            self._set_autoload_error(
                "sequencer autoload_sequence_id requires a loaded sequence library",
                source=self._sequence_library_path,
            )
            return
        try:
            entry = self._sequence_library.get_entry(seq_id)
            self._set_loaded_sequence_from_library_entry(entry)
            self._publish_lifecycle_event(
                event="load_ok",
                ok=True,
                source="autoload",
                message="sequencer autoloaded library sequence",
                payload={
                    "loaded_source": entry.path,
                    "active_sequence_id": seq_id,
                    "context_columns": self._context_columns,
                },
            )
            self._publish_log(
                severity="info",
                message=f"sequencer autoloaded library sequence: {seq_id}",
            )
        except Exception as e:
            self._set_autoload_error(str(e), source=seq_id)
            self._publish_lifecycle_event(
                event="load_failed",
                ok=False,
                source="autoload",
                message=str(e),
                payload={"active_sequence_id": seq_id},
            )
            self._publish_log(
                severity="error",
                message=f"sequencer autoload sequence_id failed for {seq_id!r}: {e}",
            )

    def _try_autoload_path(self, path: str) -> None:
        try:
            source = str(path)
            seq_text = Path(path).read_text(encoding="utf-8")
            ok, spec, diagnostics = self._load_sequence_text(text=seq_text, source=source)
            if not ok or spec is None:
                first = diagnostics[0] if diagnostics else {}
                message = str(
                    first.get("message", "sequence validation failed during autoload")
                )
                self._set_autoload_error(message, source=source)
                self._publish_lifecycle_event(
                    event="load_failed",
                    ok=False,
                    source="autoload",
                    message=message,
                    payload={"diagnostics": diagnostics, "loaded_source": source},
                )
                self._publish_log(severity="error", message=f"sequencer autoload failed: {message}")
                return
            self._set_loaded_sequence(
                spec=spec,
                text=seq_text,
                source=source,
                source_kind="autoload_path",
                active_sequence_id=None,
            )
            self._publish_lifecycle_event(
                event="load_ok",
                ok=True,
                source="autoload",
                message="sequencer autoloaded sequence",
                payload={
                    "loaded_source": source,
                    "context_columns": self._context_columns,
                },
            )
            self._publish_log(severity="info", message=f"sequencer autoloaded sequence: {source}")
        except Exception as e:
            self._set_autoload_error(str(e), source=str(path))
            self._publish_lifecycle_event(
                event="load_failed",
                ok=False,
                source="autoload",
                message=str(e),
                payload={"loaded_source": str(path)},
            )
            self._publish_log(
                severity="error",
                message=f"sequencer autoload read failed for {path!r}: {e}",
            )

    def _set_autoload_error(self, message: str, *, source: str | None) -> None:
        self._autoload_error = str(message)
        self._autoload_error_ts_wall = time.time()
        self._autoload_error_source = str(source) if source else None

    def _clear_autoload_error(self) -> None:
        self._autoload_error = None
        self._autoload_error_ts_wall = None
        self._autoload_error_source = None

    def _library_list_payload(self) -> Json:
        entries = self._sequence_library.list_entries() if self._sequence_library else []
        return {
            "configured": bool(self._sequence_library_path),
            "manifest_path": self._sequence_library_path,
            "resolved_manifest_path": (
                str(self._sequence_library.manifest_path)
                if self._sequence_library is not None
                else None
            ),
            "process_cwd": str(Path.cwd()),
            "description_policy": self._library_description_policy,
            "active_sequence_id": self._active_sequence_id,
            "autoload_sequence_id": self._autoload_sequence_id,
            "entry_count": len(entries),
            "warnings": list(getattr(self, "_sequence_library_warnings", [])),
            "last_error": getattr(self, "_sequence_library_error", None),
            "entries": entries,
        }

    @staticmethod
    def _progress_event_signature(status: Json) -> tuple[Any, ...]:
        progress = status.get("progress")
        if not isinstance(progress, dict):
            progress = {}
        return (
            status.get("run_id"),
            status.get("state"),
            status.get("current_step"),
            json.dumps(status.get("current_step_detail"), sort_keys=True),
            json.dumps(status.get("error_detail"), sort_keys=True),
            status.get("cleanup_active"),
            progress.get("completed_steps"),
            progress.get("total_steps"),
            progress.get("percent"),
            progress.get("total_steps_known"),
            progress.get("estimate_reason"),
            progress.get("approximate"),
            _bucketed(progress.get("eta_s"), 5.0),
            _bucketed(progress.get("time_percent"), 1.0),
            progress.get("scope"),
            progress.get("phase"),
            progress.get("cleanup_completed_steps"),
            progress.get("cleanup_total_steps"),
            progress.get("loop_mode"),
            progress.get("loops_completed"),
            progress.get("loops_target"),
        )

    def _maybe_publish_progress_event(self) -> None:
        if self._manager is None:
            return
        # Fast path: with the F5 tick budget, run() now calls this many times
        # per sleepless scan (previously ~once per whole scan), so building
        # the full status snapshot (progress ETA calc, dict copies of
        # env/vars, adaptive study snapshots) on every call is wasted work
        # whenever we already know the throttle below would discard it. A
        # non-terminal state that's still within the rate-limit period always
        # returns early below regardless of what the (unbuilt) signature
        # would have been, so it's safe to skip status() entirely in that
        # case rather than build it just to throw it away.
        cheap_state = self._runtime.state
        if (
            cheap_state not in {"STOPPED", "ERROR"}
            and (time.monotonic() - self._last_progress_event_mono)
            < self._progress_event_period_s
        ):
            return
        status = self._runtime.status()
        signature = self._progress_event_signature(status)
        now = time.monotonic()
        state = str(status.get("state") or "")
        force = state in {"STOPPED", "ERROR"} and signature != self._last_progress_event_signature
        if not force:
            if signature == self._last_progress_event_signature:
                return
            if (now - self._last_progress_event_mono) < self._progress_event_period_s:
                return
        payload = {
            "version": 1,
            "process_id": self._process_id,
            "run_id": status.get("run_id"),
            "state": status.get("state"),
            "current_step": status.get("current_step"),
            "current_step_detail": status.get("current_step_detail"),
            "error_detail": status.get("error_detail"),
            "cleanup_active": status.get("cleanup_active"),
            "loop_mode": status.get("loop_mode"),
            "loops_completed": status.get("loops_completed"),
            "loops_target": status.get("loops_target"),
            "progress": status.get("progress"),
        }
        try:
            self._manager.publish_event(
                topic="sequencer.progress",
                payload=payload,
                include_process_id=False,
                include_ts=True,
            )
        except Exception:
            return
        self._last_progress_event_signature = signature
        self._last_progress_event_mono = now

    def _load_sequence_text(
        self, *, text: str, source: str
    ) -> tuple[bool, Any | None, list[Json]]:
        diagnostics: list[Json] = []
        try:
            raw = load_yaml_text(text, source=source, yaml12_floats=True)
        except Exception as e:
            line = getattr(e, "line", None)
            column = getattr(e, "column", None)
            diagnostics.append(
                {
                    "severity": "error",
                    "message": str(getattr(e, "detail", None) or e),
                    "line": int(line) if isinstance(line, int) else None,
                    "column": int(column) if isinstance(column, int) else None,
                    "source": "yaml",
                }
            )
            return False, None, diagnostics

        try:
            spec = parse_sequence(raw)
        except Exception as e:
            parse_line: int | None = None
            step_path = getattr(e, "path", None)
            if isinstance(step_path, str):
                parse_line = _line_for_path(_build_step_line_map(text), step_path)
            diagnostics.append(
                {
                    "severity": "error",
                    "message": str(e),
                    "line": parse_line,
                    "column": None,
                    "source": "sequencer",
                }
            )
            return False, None, diagnostics

        condition_diagnostics = validate_sequence_conditions(spec)
        diagnostics.extend(condition_diagnostics)
        if has_error_diagnostics(condition_diagnostics):
            return False, None, diagnostics

        return True, spec, diagnostics

    def _resolve_preflight_line(self, path: str) -> int | None:
        """Longest-prefix match of a diagnostic path against the step line map,
        so a diagnostic on a field (e.g. `steps[0].call.action`) resolves to its
        enclosing step's source line."""
        line_map = getattr(self, "_preflight_line_map", None)
        if not line_map:
            return None
        best_line: int | None = None
        best_len = -1
        for key, line in line_map.items():
            if (
                path == key
                or path.startswith(f"{key}.")
                or path.startswith(f"{key}[")
            ) and len(key) > best_len:
                best_line = line
                best_len = len(key)
        return best_line

    def _preflight_diag(
        self,
        *,
        severity: str,
        path: str,
        message: str,
        code: str | None = None,
        details: Json | None = None,
    ) -> Json:
        item: Json = {
            "severity": str(severity or "warning").lower(),
            "path": path,
            "message": message,
            "source": "sequencer.preflight",
            "line": self._resolve_preflight_line(path),
            "column": None,
        }
        if code:
            item["code"] = code
        if isinstance(details, dict) and details:
            item["details"] = details
        return item

    @staticmethod
    def _preflight_has_errors(diagnostics: list[Json]) -> bool:
        return any(str(item.get("severity", "")).lower() == "error" for item in diagnostics)

    @staticmethod
    def _preflight_summary(diagnostics: list[Json]) -> Json:
        summary: Json = {"errors": 0, "warnings": 0, "infos": 0}
        for item in diagnostics:
            sev = str(item.get("severity", "")).strip().lower()
            if sev == "error":
                summary["errors"] = int(summary["errors"]) + 1
            elif sev == "warning":
                summary["warnings"] = int(summary["warnings"]) + 1
            else:
                summary["infos"] = int(summary["infos"]) + 1
        return summary

    @staticmethod
    def _preflight_is_template_text(value: Any) -> bool:
        return isinstance(value, str) and "${" in value

    @staticmethod
    def _preflight_member_name_from_params(raw_params: Any) -> str | None:
        if not isinstance(raw_params, dict):
            return None
        raw_name = raw_params.get("name")
        if SequencerProcess._preflight_is_template_text(raw_name):
            return None
        if not isinstance(raw_name, str):
            return None
        name = raw_name.strip()
        return name if name else None

    @staticmethod
    def _preflight_parse_capabilities(result: Any) -> dict[str, Json] | None:
        if not isinstance(result, dict):
            return None
        members_raw = result.get("members")
        if not isinstance(members_raw, list):
            return None
        members: dict[str, Json] = {}
        for item in members_raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            if name:
                members[name] = item
        return members

    def _preflight_render(
        self,
        *,
        value: Any,
        env: dict[str, Any],
        path: str,
        diagnostics: list[Json],
    ) -> Any:
        try:
            return render_templates(value, env)
        except Exception as e:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="template_unresolved",
                    message=f"template render failed during preflight: {e}",
                )
            )
            return value

    @staticmethod
    def _preflight_load_devices(resp: Any) -> set[str]:
        out: set[str] = set()
        if not isinstance(resp, dict):
            return out
        devices = resp.get("devices")
        if not isinstance(devices, list):
            return out
        for item in devices:
            if not isinstance(item, dict):
                continue
            device_id = str(item.get("device_id", "")).strip()
            if device_id:
                out.add(device_id)
        return out

    @staticmethod
    def _preflight_load_telemetry_signals(resp: Any) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        if not isinstance(resp, dict):
            return out
        result = resp.get("result")
        if not isinstance(result, dict):
            return out
        devices = result.get("devices")
        if not isinstance(devices, list):
            return out
        for item in devices:
            if not isinstance(item, dict):
                continue
            device_id = str(item.get("device_id", "")).strip()
            if not device_id:
                continue
            signals: set[str] = set()
            raw_signals = item.get("signals")
            if isinstance(raw_signals, list):
                for raw_signal in raw_signals:
                    signal = str(raw_signal).strip()
                    if signal:
                        signals.add(signal)
            out[device_id] = signals
        return out

    @staticmethod
    def _preflight_load_stream_names(resp: Any) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        if not isinstance(resp, dict) or not bool(resp.get("ok", False)):
            return out
        result = resp.get("result")
        if not isinstance(result, list):
            return out
        for item in result:
            if not isinstance(item, dict):
                continue
            device_id = str(item.get("device_id", "")).strip()
            if not device_id:
                continue
            streams = SequencerProcess._preflight_collect_stream_names(
                item.get("stream_calls")
            )
            out[device_id] = streams
        return out

    @staticmethod
    def _preflight_collect_stream_names(stream_calls: Any) -> set[str]:
        streams: set[str] = set()
        if not isinstance(stream_calls, list):
            return streams
        for call in stream_calls:
            if not isinstance(call, dict):
                continue
            outputs = call.get("outputs")
            if not isinstance(outputs, list):
                continue
            for output in outputs:
                if not isinstance(output, dict):
                    continue
                stream = str(output.get("stream", "")).strip()
                if stream:
                    streams.add(stream)
        return streams

    def _preflight_check_member_access(
        self,
        *,
        device_id: str,
        member_name: str,
        path: str,
        mode: str,
        diagnostics: list[Json],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        members = capabilities_by_device.get(device_id)
        if not members:
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=path,
                    code="capabilities_unavailable",
                    message=f"could not verify member {member_name!r} on {device_id!r}",
                    details={"device_id": device_id, "member": member_name},
                )
            )
            return
        spec = members.get(member_name)
        if spec is None:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="unknown_member",
                    message=f"unknown member {member_name!r} on {device_id!r}",
                    details={"device_id": device_id, "member": member_name},
                )
            )
            return
        readable = bool(spec.get("readable"))
        settable = bool(spec.get("settable"))
        if mode == "read" and not readable:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="member_not_readable",
                    message=f"member {member_name!r} is not readable on {device_id!r}",
                    details={"device_id": device_id, "member": member_name},
                )
            )
        if mode == "write" and not settable:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="member_not_settable",
                    message=f"member {member_name!r} is not settable on {device_id!r}",
                    details={"device_id": device_id, "member": member_name},
                )
            )

    def _preflight_check_stream_name(
        self,
        *,
        device_id: str,
        stream_name: str,
        path: str,
        diagnostics: list[Json],
        stream_names_by_device: dict[str, set[str]],
    ) -> None:
        streams = stream_names_by_device.get(device_id)
        if not streams:
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=path,
                    code="stream_schema_unavailable",
                    message=f"could not verify stream {stream_name!r} on {device_id!r}",
                    details={"device_id": device_id, "stream": stream_name},
                )
            )
            return
        if stream_name not in streams:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="unknown_stream",
                    message=f"unknown stream {stream_name!r} on {device_id!r}",
                    details={"device_id": device_id, "stream": stream_name},
                )
            )

    def _preflight_check_call_action(
        self,
        *,
        device_id: str,
        action: str,
        path: str,
        diagnostics: list[Json],
        device_ids: set[str],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        if device_id not in device_ids:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="unknown_device",
                    message=f"unknown device {device_id!r}",
                    details={"device_id": device_id},
                )
            )
            return
        if action in _DRIVER_BUILTIN_ACTIONS:
            return
        members = capabilities_by_device.get(device_id)
        if not members:
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=path,
                    code="capabilities_unavailable",
                    message=f"could not verify action {action!r} on {device_id!r}",
                    details={"device_id": device_id, "action": action},
                )
            )
            return
        if action not in members:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="unknown_action",
                    message=f"unknown action {action!r} on {device_id!r}",
                    details={"device_id": device_id, "action": action},
                )
            )

    def _preflight_scan_value_sources(
        self,
        *,
        value: Any,
        path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        rendered = self._preflight_render(
            value=value,
            env=env,
            path=path,
            diagnostics=diagnostics,
        )
        if isinstance(rendered, list):
            self._preflight_scan_value_sources_list(
                rendered=rendered,
                path=path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            return
        if not isinstance(rendered, dict):
            return
        self._preflight_scan_value_sources_mapping(
            rendered=rendered,
            path=path,
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )

    def _preflight_scan_value_sources_list(
        self,
        *,
        rendered: list[Any],
        path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        for index, item in enumerate(rendered):
            self._preflight_scan_value_sources(
                value=item,
                path=f"{path}[{index}]",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )

    def _preflight_scan_value_sources_mapping(
        self,
        *,
        rendered: dict[str, Any],
        path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        telemetry_spec = rendered.get("telemetry")
        if telemetry_spec is not None:
            self._preflight_scan_telemetry_source(
                telemetry_spec=telemetry_spec,
                path=path,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
            )

        call_spec = rendered.get("call")
        if call_spec is not None:
            self._preflight_scan_call_source(
                call_spec=call_spec,
                path=path,
                diagnostics=diagnostics,
                device_ids=device_ids,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
        self._preflight_scan_rendered_nested_sources(
            rendered=rendered,
            path=path,
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )

    def _preflight_scan_rendered_nested_sources(
        self,
        *,
        rendered: dict[str, Any],
        path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        for key, nested in rendered.items():
            self._preflight_scan_value_sources(
                value=nested,
                path=f"{path}.{key}",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )

    def _preflight_scan_telemetry_source(
        self,
        *,
        telemetry_spec: Any,
        path: str,
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
    ) -> None:
        if not isinstance(telemetry_spec, dict):
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{path}.telemetry",
                    code="invalid_telemetry_source",
                    message="telemetry source must be a dict",
                )
            )
            return
        device = telemetry_spec.get("device")
        process = telemetry_spec.get("process")
        signal = telemetry_spec.get("signal")
        if (
            self._preflight_is_template_text(device)
            or self._preflight_is_template_text(process)
            or self._preflight_is_template_text(signal)
        ):
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=f"{path}.telemetry",
                    code="dynamic_telemetry_ref_unchecked",
                    message="telemetry device/process/signal is dynamic and was not checked",
                )
            )
            return
        device_id = str(device or "").strip()
        process_id = str(process or "").strip()
        signal_name = str(signal or "").strip()
        if device_id and process_id:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{path}.telemetry",
                    code="invalid_telemetry_source",
                    message="telemetry source may set only one of device or process",
                )
            )
            return
        if (not device_id and not process_id) or not signal_name:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{path}.telemetry",
                    code="invalid_telemetry_source",
                    message="telemetry source requires non-empty device/process and signal",
                )
            )
            return
        if process_id:
            return
        if device_id not in device_ids:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{path}.telemetry.device",
                    code="unknown_device",
                    message=f"unknown device {device_id!r}",
                    details={"device_id": device_id},
                )
            )
        known_signals = telemetry_signals_by_device.get(device_id)
        if not known_signals:
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=f"{path}.telemetry.signal",
                    code="telemetry_schema_unavailable",
                    message=f"could not verify signal {signal_name!r} on {device_id!r}",
                    details={"device_id": device_id, "signal": signal_name},
                )
            )
            return
        if signal_name not in known_signals:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{path}.telemetry.signal",
                    code="unknown_signal",
                    message=f"unknown signal {signal_name!r} on {device_id!r}",
                    details={"device_id": device_id, "signal": signal_name},
                )
            )

    def _preflight_scan_call_source(
        self,
        *,
        call_spec: Any,
        path: str,
        diagnostics: list[Json],
        device_ids: set[str],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        if not isinstance(call_spec, dict):
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{path}.call",
                    code="invalid_call_source",
                    message="call source must be a dict",
                )
            )
            return
        target = self._preflight_static_call_target(
            device=call_spec.get("device"),
            process=call_spec.get("process"),
            action=call_spec.get("action"),
            path=f"{path}.call",
            source_label="call source",
            diagnostics=diagnostics,
        )
        if target is None:
            return
        device_id, action_name = target
        self._preflight_check_call_action(
            device_id=device_id,
            action=action_name,
            path=f"{path}.call.action",
            diagnostics=diagnostics,
            device_ids=device_ids,
            capabilities_by_device=capabilities_by_device,
        )
        self._preflight_check_call_params(
            device_id=device_id,
            action=action_name,
            params=call_spec.get("params"),
            path=f"{path}.call",
            diagnostics=diagnostics,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )

    def _preflight_static_call_target(
        self,
        *,
        device: Any,
        process: Any,
        action: Any,
        path: str,
        source_label: str,
        diagnostics: list[Json],
    ) -> tuple[str, str] | None:
        if self._preflight_has_dynamic_call_target(device, process, action):
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=path,
                    code="dynamic_call_ref_unchecked",
                    message="call device/process/action is dynamic and was not checked",
                )
            )
            return None
        device_id = str(device or "").strip()
        process_id = str(process or "").strip()
        action_name = str(action or "").strip()
        if device_id and process_id:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="invalid_call_source",
                    message=f"{source_label} may set only one of device or process",
                )
            )
            return None
        if (not device_id and not process_id) or not action_name:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="invalid_call_source",
                    message=f"{source_label} requires non-empty device/process and action",
                )
            )
            return None
        if process_id:
            return None
        return device_id, action_name

    def _preflight_has_dynamic_call_target(
        self, device: Any, process: Any, action: Any
    ) -> bool:
        return (
            self._preflight_is_template_text(device)
            or self._preflight_is_template_text(process)
            or self._preflight_is_template_text(action)
        )

    def _preflight_check_call_params(
        self,
        *,
        device_id: str,
        action: str,
        params: Any,
        path: str,
        diagnostics: list[Json],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        if action in {"get", "set"}:
            member_name = self._preflight_member_name_from_params(params)
            if member_name:
                self._preflight_check_member_access(
                    device_id=device_id,
                    member_name=member_name,
                    path=f"{path}.params.name",
                    mode="read" if action == "get" else "write",
                    diagnostics=diagnostics,
                    capabilities_by_device=capabilities_by_device,
                )
            else:
                diagnostics.append(
                    self._preflight_diag(
                        severity="warning",
                        path=f"{path}.params.name",
                        code="dynamic_member_name_unchecked",
                        message=(
                            "member name for get/set is dynamic or missing and "
                            "was not checked"
                        ),
                    )
                )
        if action == "stream.context.set":
            if isinstance(params, dict):
                stream = params.get("stream")
                if self._preflight_is_template_text(stream):
                    diagnostics.append(
                        self._preflight_diag(
                            severity="warning",
                            path=f"{path}.params.stream",
                            code="dynamic_stream_name_unchecked",
                            message="stream name is dynamic and was not checked",
                        )
                    )
                elif isinstance(stream, str) and stream.strip():
                    self._preflight_check_stream_name(
                        device_id=device_id,
                        stream_name=stream.strip(),
                        path=f"{path}.params.stream",
                        diagnostics=diagnostics,
                        stream_names_by_device=stream_names_by_device,
                    )

    def _preflight_scan_sources(
        self,
        *,
        value: Any,
        path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        self._preflight_scan_value_sources(
            value=value,
            path=path,
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )

    @staticmethod
    def _preflight_refresh_vars_binding(env: dict[str, Any]) -> None:
        env["vars"] = to_attrdict(
            {
                key: value
                for key, value in env.items()
                if isinstance(key, str) and key != "vars"
            }
        )

    def _preflight_validate_call_step_action(
        self,
        *,
        step: CallStep,
        step_path: str,
        diagnostics: list[Json],
        device_ids: set[str],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        device_id = str(step.device).strip()
        action = str(step.action).strip()
        if step.process:
            return
        self._preflight_check_call_action(
            device_id=device_id,
            action=action,
            path=f"{step_path}.call.action",
            diagnostics=diagnostics,
            device_ids=device_ids,
            capabilities_by_device=capabilities_by_device,
        )
        if action in {"get", "set"}:
            member_name = self._preflight_member_name_from_params(step.params)
            if member_name:
                self._preflight_check_member_access(
                    device_id=device_id,
                    member_name=member_name,
                    path=f"{step_path}.call.params.name",
                    mode="read" if action == "get" else "write",
                    diagnostics=diagnostics,
                    capabilities_by_device=capabilities_by_device,
                )
            else:
                diagnostics.append(
                    self._preflight_diag(
                        severity="warning",
                        path=f"{step_path}.call.params.name",
                        code="dynamic_member_name_unchecked",
                        message=(
                            "member name for get/set is dynamic or missing and was not checked"
                        ),
                    )
                )
        if action == "stream.context.set":
            stream = step.params.get("stream")
            if self._preflight_is_template_text(stream):
                diagnostics.append(
                    self._preflight_diag(
                        severity="warning",
                        path=f"{step_path}.call.params.stream",
                        code="dynamic_stream_name_unchecked",
                        message="stream name is dynamic and was not checked",
                    )
                )
            elif isinstance(stream, str) and stream.strip():
                self._preflight_check_stream_name(
                    device_id=device_id,
                    stream_name=stream.strip(),
                    path=f"{step_path}.call.params.stream",
                    diagnostics=diagnostics,
                    stream_names_by_device=stream_names_by_device,
                )

    def _preflight_handle_call_step(
        self,
        *,
        step: CallStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        if (
            self._preflight_is_template_text(step.device)
            or self._preflight_is_template_text(step.process)
            or self._preflight_is_template_text(step.action)
        ):
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=f"{step_path}.call",
                    code="dynamic_call_ref_unchecked",
                    message="call device/process/action is dynamic and was not checked",
                )
            )
        else:
            self._preflight_validate_call_step_action(
                step=step,
                step_path=step_path,
                diagnostics=diagnostics,
                device_ids=device_ids,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
        self._preflight_scan_sources(
            value=step.params,
            path=f"{step_path}.call.params",
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )
        if step.save_as:
            env[str(step.save_as)] = {}
        if step.extract:
            env[str(step.save_as) if step.save_as else "value"] = 0
        if isinstance(step.assign, dict):
            for key in step.assign:
                key_name = str(key).strip()
                if key_name:
                    env[key_name] = 0
        self._preflight_refresh_vars_binding(env)

    def _preflight_handle_set_step(
        self,
        *,
        step: SetStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        device_id = str(step.device).strip()
        member_name = str(step.name).strip()
        if self._preflight_is_template_text(step.device):
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path=f"{step_path}.set.device",
                    code="dynamic_action_unchecked",
                    message="set device is dynamic and was not checked",
                )
            )
        else:
            if device_id not in device_ids:
                diagnostics.append(
                    self._preflight_diag(
                        severity="error",
                        path=f"{step_path}.set.device",
                        code="unknown_device",
                        message=f"unknown device {device_id!r}",
                        details={"device_id": device_id},
                    )
                )
            else:
                self._preflight_check_member_access(
                    device_id=device_id,
                    member_name=member_name,
                    path=f"{step_path}.set.name",
                    mode="write",
                    diagnostics=diagnostics,
                    capabilities_by_device=capabilities_by_device,
                )
        self._preflight_scan_sources(
            value=step.value,
            path=f"{step_path}.set.value",
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )

    def _preflight_handle_wait_until_step(
        self,
        *,
        step: WaitUntilStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        wait_env = dict(env)
        wait_env.setdefault("sample", 0)
        wait_env.setdefault("sample_reduced", 0)
        wait_env.setdefault("samples", [])
        self._preflight_refresh_vars_binding(wait_env)
        self._preflight_scan_sources(
            value=step.raw,
            path=f"{step_path}.wait_until",
            env=wait_env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )
        env.setdefault("sample", 0)
        env.setdefault("sample_reduced", 0)
        env.setdefault("samples", [])
        self._preflight_refresh_vars_binding(env)

    def _preflight_parse_stream_target(
        self,
        *,
        item: Any,
        path: str,
        diagnostics: list[Json],
    ) -> tuple[str, str] | None:
        device_id = ""
        stream_name = ""
        if isinstance(item, dict):
            device_raw = item.get("device")
            stream_raw = item.get("stream")
            if self._preflight_is_template_text(device_raw) or self._preflight_is_template_text(
                stream_raw
            ):
                diagnostics.append(
                    self._preflight_diag(
                        severity="warning",
                        path=path,
                        code="dynamic_stream_name_unchecked",
                        message="stream target is dynamic and was not checked",
                    )
                )
                return None
            device_id = str(device_raw or "").strip()
            stream_name = str(stream_raw or "").strip()
        elif isinstance(item, str):
            if self._preflight_is_template_text(item):
                diagnostics.append(
                    self._preflight_diag(
                        severity="warning",
                        path=path,
                        code="dynamic_stream_name_unchecked",
                        message="stream target is dynamic and was not checked",
                    )
                )
                return None
            raw = item.strip()
            if "." in raw:
                device_id, stream_name = raw.split(".", 1)
            elif "/" in raw:
                device_id, stream_name = raw.split("/", 1)
        if not device_id or not stream_name:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=path,
                    code="invalid_stream_target",
                    message="stream target must include non-empty device and stream",
                )
            )
            return None
        return device_id, stream_name

    def _preflight_handle_set_context_step(
        self,
        *,
        step: SetContextStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        streams_rendered = self._preflight_render(
            value=step.streams,
            env=env,
            path=f"{step_path}.set_context.streams",
            diagnostics=diagnostics,
        )
        if isinstance(streams_rendered, list):
            for stream_index, item in enumerate(streams_rendered):
                item_path = f"{step_path}.set_context.streams[{stream_index}]"
                resolved = self._preflight_parse_stream_target(
                    item=item,
                    path=item_path,
                    diagnostics=diagnostics,
                )
                if resolved is None:
                    continue
                device_id, stream_name = resolved
                if device_id not in device_ids:
                    diagnostics.append(
                        self._preflight_diag(
                            severity="error",
                            path=item_path,
                            code="unknown_device",
                            message=f"unknown device {device_id!r}",
                            details={"device_id": device_id},
                        )
                    )
                    continue
                self._preflight_check_stream_name(
                    device_id=device_id,
                    stream_name=stream_name,
                    path=item_path,
                    diagnostics=diagnostics,
                    stream_names_by_device=stream_names_by_device,
                )
        self._preflight_scan_sources(
            value=step.fields,
            path=f"{step_path}.set_context.fields",
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )

    def _preflight_handle_for_step(
        self,
        *,
        step: ForStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
        use_stack: tuple[str, ...],
    ) -> None:
        rendered_in = self._preflight_render(
            value=step.in_expr,
            env=env,
            path=f"{step_path}.for.in",
            diagnostics=diagnostics,
        )
        if isinstance(rendered_in, dict):
            raw_gen = rendered_in.get("gen")
            if isinstance(raw_gen, dict):
                try:
                    _ = generate_from_gen(raw_gen, env=env, serpentine_index=None)
                except Exception as e:
                    diagnostics.append(
                        self._preflight_diag(
                            severity="error",
                            path=f"{step_path}.for.in.gen",
                            code="invalid_generator",
                            message=f"invalid generator config: {e}",
                        )
                    )
        nested_env = dict(env)
        for target in step.bind.values():
            target_name = str(target).strip()
            if target_name:
                nested_env[target_name] = 0
        self._preflight_refresh_vars_binding(nested_env)
        self._preflight_steps(
            steps=step.body,
            path=f"{step_path}.for.do",
            env=nested_env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
            use_stack=use_stack,
        )

    def _preflight_handle_assign_step(
        self,
        *,
        step: AssignStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
    ) -> None:
        self._preflight_scan_sources(
            value=step.values,
            path=f"{step_path}.assign",
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )
        for key in step.values:
            key_name = str(key).strip()
            if key_name:
                env[key_name] = 0
        self._preflight_refresh_vars_binding(env)

    def _preflight_handle_use_step(
        self,
        *,
        step: UseStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
        use_stack: tuple[str, ...],
    ) -> None:
        sequence_id = str(step.sequence_id).strip()
        self._preflight_scan_sources(
            value=step.args or {},
            path=f"{step_path}.use.args",
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )
        if not self._sequence_library_path:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{step_path}.use.id",
                    code="library_not_configured",
                    message="use step requires sequence_library_path",
                )
            )
            return
        if sequence_id in use_stack:
            cycle = " -> ".join([*use_stack, sequence_id])
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{step_path}.use.id",
                    code="use_cycle",
                    message=f"recursive use sequence detected: {cycle}",
                )
            )
            return
        try:
            nested_spec = self._resolve_use_sequence_spec(sequence_id)
        except Exception as e:
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{step_path}.use.id",
                    code="unknown_use_sequence",
                    message=f"cannot resolve use.id {sequence_id!r}: {e}",
                )
            )
            return
        nested_env = dict(env)
        for key, value in dict(nested_spec.vars).items():
            nested_env[str(key)] = value
        self._preflight_refresh_vars_binding(nested_env)
        self._preflight_steps(
            steps=nested_spec.steps,
            path=f"{step_path}.use.do",
            env=nested_env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
            use_stack=(*use_stack, sequence_id),
        )

    def _preflight_handle_adaptive_step(
        self,
        *,
        step: AdaptiveStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
        use_stack: tuple[str, ...],
    ) -> None:
        adaptive_env = dict(env)
        for target in step.bind.values():
            target_name = str(target).strip()
            if target_name:
                adaptive_env[target_name] = 0
        self._preflight_refresh_vars_binding(adaptive_env)
        rendered_controller = self._preflight_render(
            value=step.controller,
            env=adaptive_env,
            path=f"{step_path}.adaptive.controller",
            diagnostics=diagnostics,
        )
        rendered_space = self._preflight_render(
            value=step.space,
            env=adaptive_env,
            path=f"{step_path}.adaptive.space",
            diagnostics=diagnostics,
        )
        if not isinstance(rendered_controller, dict):
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{step_path}.adaptive.controller",
                    code="invalid_controller",
                    message="adaptive.controller must render to a dict",
                )
            )
        if not isinstance(rendered_space, dict):
            diagnostics.append(
                self._preflight_diag(
                    severity="error",
                    path=f"{step_path}.adaptive.space",
                    code="invalid_space",
                    message="adaptive.space must render to a dict",
                )
            )
        if isinstance(rendered_controller, dict) and isinstance(rendered_space, dict):
            repeats_raw = step.observe.get("repeats", 1)
            try:
                repeats = int(repeats_raw)
                if repeats <= 0:
                    repeats = 1
            except Exception:
                repeats = 1
            try:
                from ..adaptive import create_adaptive_controller

                _ = create_adaptive_controller(
                    controller_spec=rendered_controller,
                    space=rendered_space,
                    repeats=repeats,
                )
            except Exception as e:
                diagnostics.append(
                    self._preflight_diag(
                        severity="error",
                        path=f"{step_path}.adaptive",
                        code="invalid_adaptive_controller",
                        message=f"adaptive controller setup failed: {e}",
                    )
                )
        self._preflight_scan_sources(
            value=step.observe,
            path=f"{step_path}.adaptive.observe",
            env=adaptive_env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
        )
        self._preflight_steps(
            steps=step.body,
            path=f"{step_path}.adaptive.do",
            env=adaptive_env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
            use_stack=use_stack,
        )

    def _preflight_dispatch_primary_step(
        self,
        *,
        step: Step,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
        use_stack: tuple[str, ...],
    ) -> bool:
        if isinstance(step, CallStep):
            self._preflight_handle_call_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            return True
        if isinstance(step, SetStep):
            self._preflight_handle_set_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            return True
        if isinstance(step, WaitUntilStep):
            self._preflight_handle_wait_until_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            return True
        if isinstance(step, SetContextStep):
            self._preflight_handle_set_context_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            return True
        if isinstance(step, ForStep):
            self._preflight_handle_for_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True
        if isinstance(step, AssignStep):
            self._preflight_handle_assign_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            return True
        if isinstance(step, UseStep):
            self._preflight_handle_use_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True
        if isinstance(step, AdaptiveStep):
            self._preflight_handle_adaptive_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True
        return False

    def _preflight_recurse_steps(
        self,
        *,
        steps: list[Step],
        path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
        use_stack: tuple[str, ...],
    ) -> None:
        self._preflight_steps(
            steps=steps,
            path=path,
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
            use_stack=use_stack,
        )

    @staticmethod
    def _preflight_parallel_operation_target(
        operation: CallStep | SetStep, env: dict[str, Any]
    ) -> tuple[str, str] | None:
        try:
            if isinstance(operation, SetStep):
                device = str(render_templates(operation.device, env) or "").strip()
                return ("device", device) if device else None
            device = str(render_templates(operation.device, env) or "").strip()
            process = str(
                render_templates(operation.process or "", env) or ""
            ).strip()
            if device and not process:
                return ("device", device)
            if process and not device:
                return ("process", process)
        except Exception:
            # Existing call/set preflight reports unresolved templates. Runtime
            # repeats conflict validation after rendering the actual loop env.
            pass
        return None

    def _preflight_parallel_branch_refs(
        self, branch: Step, env: dict[str, Any]
    ) -> tuple[set[str], set[tuple[str, str]]]:
        outputs: set[str] = set()
        targets: set[tuple[str, str]] = set()
        for operation in parallel_branch_operations(branch, env):
            outputs.update(parallel_step_output_names(operation.step))
            target = self._preflight_parallel_operation_target(operation.step, env)
            if target is not None:
                targets.add(target)
        return outputs, targets

    def _preflight_parallel_conflicts(
        self,
        *,
        branch_index: int,
        branch_path: str,
        outputs: set[str],
        targets: set[tuple[str, str]],
        output_owners: dict[str, int],
        target_owners: dict[tuple[str, str], int],
        diagnostics: list[Json],
    ) -> None:
        for output_name in outputs:
            owner = output_owners.setdefault(output_name, branch_index)
            if owner != branch_index:
                diagnostics.append(
                    self._preflight_diag(
                        severity="error",
                        path=branch_path,
                        code="parallel_output_conflict",
                        message=(
                            f"parallel branches {owner} and {branch_index} both "
                            f"write output {output_name!r}"
                        ),
                    )
                )
        for target in targets:
            owner = target_owners.setdefault(target, branch_index)
            if owner != branch_index:
                kind, target_id = target
                diagnostics.append(
                    self._preflight_diag(
                        severity="error",
                        path=branch_path,
                        code="parallel_target_conflict",
                        message=(
                            f"parallel branches {owner} and {branch_index} both "
                            f"target {kind} {target_id!r}"
                        ),
                    )
                )

    def _preflight_handle_parallel_step(
        self,
        *,
        step: ParallelStep,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
    ) -> None:
        target_owners: dict[tuple[str, str], int] = {}
        output_owners: dict[str, int] = {}
        for branch_index, branch in enumerate(step.body):
            if getattr(branch, "disabled", False):
                continue
            branch_path = f"{step_path}.parallel.do[{branch_index}]"
            try:
                outputs, targets = self._preflight_parallel_branch_refs(branch, env)
            except ValueError as exc:
                diagnostics.append(
                    self._preflight_diag(
                        severity="error",
                        path=branch_path,
                        code="parallel_unsupported_branch",
                        message=str(exc),
                    )
                )
                continue
            self._preflight_parallel_conflicts(
                branch_index=branch_index,
                branch_path=branch_path,
                outputs=outputs,
                targets=targets,
                output_owners=output_owners,
                target_owners=target_owners,
                diagnostics=diagnostics,
            )

    def _preflight_dispatch_structural_step(
        self,
        *,
        step: Step,
        step_path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
        use_stack: tuple[str, ...],
    ) -> bool:
        if isinstance(step, RepeatStep):
            self._preflight_recurse_steps(
                steps=step.body,
                path=f"{step_path}.repeat.do",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True

        if isinstance(step, IfStep):
            self._preflight_scan_sources(
                value=step.condition,
                path=f"{step_path}.if.condition",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            self._preflight_recurse_steps(
                steps=step.then_steps,
                path=f"{step_path}.if.then",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            self._preflight_recurse_steps(
                steps=step.else_steps or [],
                path=f"{step_path}.if.else",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True

        if isinstance(step, WhileStep):
            self._preflight_scan_sources(
                value=step.condition,
                path=f"{step_path}.while.condition",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
            )
            self._preflight_recurse_steps(
                steps=step.body,
                path=f"{step_path}.while.do",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True

        if isinstance(step, AtomicStep):
            if _steps_contain_parallel(step.body):
                diagnostics.append(
                    self._preflight_diag(
                        severity="error",
                        path=f"{step_path}.atomic.do",
                        code="atomic_parallel_unsupported",
                        message="parallel is not allowed inside an atomic block",
                    )
                )
            self._preflight_recurse_steps(
                steps=step.body,
                path=f"{step_path}.atomic.do",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True

        if isinstance(step, ParallelStep):
            self._preflight_handle_parallel_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
            )
            self._preflight_recurse_steps(
                steps=step.body,
                path=f"{step_path}.parallel.do",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True

        if isinstance(step, TryStep):
            self._preflight_recurse_steps(
                steps=step.body,
                path=f"{step_path}.try.do",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            self._preflight_recurse_steps(
                steps=step.finally_steps,
                path=f"{step_path}.try.finally",
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            )
            return True

        if isinstance(step, (SleepStep, PauseStep)):
            return True
        return False

    def _preflight_steps(
        self,
        *,
        steps: list[Step],
        path: str,
        env: dict[str, Any],
        diagnostics: list[Json],
        device_ids: set[str],
        telemetry_signals_by_device: dict[str, set[str]],
        stream_names_by_device: dict[str, set[str]],
        capabilities_by_device: dict[str, dict[str, Json] | None],
        use_stack: tuple[str, ...],
    ) -> None:
        for index, step in enumerate(steps):
            step_path = f"{path}[{index}]"
            if getattr(step, "disabled", False):
                continue
            if self._preflight_dispatch_primary_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            ):
                continue
            if self._preflight_dispatch_structural_step(
                step=step,
                step_path=step_path,
                env=env,
                diagnostics=diagnostics,
                device_ids=device_ids,
                telemetry_signals_by_device=telemetry_signals_by_device,
                stream_names_by_device=stream_names_by_device,
                capabilities_by_device=capabilities_by_device,
                use_stack=use_stack,
            ):
                continue

    def _preflight_sequence_spec(
        self, spec: SequenceSpec, *, text: str | None = None
    ) -> list[Json]:
        # Source-line map for diagnostics (best-effort; empty if text is absent
        # or unparseable, in which case diagnostics simply carry no line).
        self._preflight_line_map = _build_step_line_map(text, spec)
        diagnostics: list[Json] = []

        list_devices_resp = self._require_manager().call({"type": "manager.devices.list"})
        device_ids = self._preflight_load_devices(list_devices_resp)
        if not device_ids:
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path="sequence",
                    code="device_inventory_unavailable",
                    message="device inventory unavailable; checks may be incomplete",
                )
            )

        telemetry_schema_resp = self._require_manager().call({"action": "manager.telemetry.schema.list"})
        telemetry_signals_by_device = self._preflight_load_telemetry_signals(
            telemetry_schema_resp
        )
        if not telemetry_signals_by_device:
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path="sequence",
                    code="telemetry_schema_unavailable",
                    message="telemetry schema unavailable; signal checks may be incomplete",
                )
            )

        device_config_resp = self._require_manager().call({"type": "device.config.list"})
        stream_names_by_device = self._preflight_load_stream_names(device_config_resp)
        if not stream_names_by_device:
            diagnostics.append(
                self._preflight_diag(
                    severity="warning",
                    path="sequence",
                    code="stream_schema_unavailable",
                    message="stream schema unavailable; stream checks may be incomplete",
                )
            )

        # Capabilities are already cached per device in the manager.devices.list
        # snapshot (set at registration / federation sync), so read them from
        # there instead of issuing a blocking `capabilities` RPC per device.
        # Probing every device serially stalled preflight whenever any device
        # (e.g. an offline federated peer) was slow/unreachable, blowing past the
        # gateway RPC timeout even for a trivial sequence. Reading the snapshot is
        # reachability-free; devices with no cached capabilities still surface as
        # `capabilities_unavailable` warnings when referenced.
        capabilities_by_device: dict[str, dict[str, Json] | None] = {}
        snapshot_devices = (
            list_devices_resp.get("devices")
            if isinstance(list_devices_resp, dict)
            else None
        )
        if isinstance(snapshot_devices, list):
            for item in snapshot_devices:
                if not isinstance(item, dict):
                    continue
                device_id = str(item.get("device_id", "")).strip()
                if device_id:
                    capabilities_by_device[device_id] = (
                        self._preflight_parse_capabilities(item.get("capabilities"))
                    )

        env = dict(spec.vars)
        env["vars"] = to_attrdict(dict(spec.vars))
        self._preflight_steps(
            steps=spec.steps,
            path="steps",
            env=env,
            diagnostics=diagnostics,
            device_ids=device_ids,
            telemetry_signals_by_device=telemetry_signals_by_device,
            stream_names_by_device=stream_names_by_device,
            capabilities_by_device=capabilities_by_device,
            use_stack=(),
        )
        return diagnostics

    @staticmethod
    def _normalize_call_response(resp: Json | None) -> Json:
        if resp is None:
            return {"ok": False, "error": "timeout"}
        if not isinstance(resp, dict):
            return {"ok": False, "error": "bad response"}
        if "ok" in resp:
            return resp
        status = resp.get("status")
        if status == "OK":
            return {"ok": True, "result": resp.get("result")}
        if status == "ERROR":
            return {"ok": False, "error": resp.get("error", "unknown")}
        return resp

    def _new_parallel_client(self) -> ManagerClient:
        return ManagerClient(
            ctx=self._ctx,
            manager_rpc=self._manager_rpc,
            manager_pub=self._manager_pub,
            rpc_timeout_ms=self._rpc_timeout_ms,
            process_id=self._process_id,
            subscribe_telemetry=False,
        )

    def _run_parallel_branch(
        self, plan: ParallelBranchPlan, client: ManagerClient
    ) -> ParallelBranchResult:
        def call_device(
            device_id: str, action: str, params: dict[str, Any]
        ) -> Json:
            req = {
                "type": "command",
                "device_id": device_id,
                "action": action,
                "params": params,
            }
            return self._normalize_call_response(client.call(req))

        def call_process(
            process_id: str, action: str, params: dict[str, Any]
        ) -> Json:
            req = {
                "type": "manager.processes.rpc",
                "process_id": process_id,
                "request": {"type": action, "params": params},
            }
            return self._normalize_call_response(client.call(req))

        return run_parallel_branch(
            plan,
            call_device=call_device,
            call_process=call_process,
        )

    def _begin_parallel(self, plans: list[ParallelBranchPlan]) -> _ParallelDispatch:
        futures = [(plan, self._parallel_workers.submit(plan)) for plan in plans]
        for _plan, future in futures:
            future.add_done_callback(self._wakeup.ring)
        return _ParallelDispatch(futures=futures)

    @staticmethod
    def _poll_parallel(
        state: _ParallelDispatch,
    ) -> tuple[bool, list[ParallelBranchResult] | None]:
        if any(not future.done() for _plan, future in state.futures):
            return False, None
        results: list[ParallelBranchResult] = []
        for plan, future in state.futures:
            try:
                results.append(future.result())
            except Exception as exc:
                results.append(
                    ParallelBranchResult(
                        index=plan.index,
                        ok=False,
                        outputs={},
                        error=str(exc),
                        path=plan.path,
                    )
                )
        return True, results

    def _call_device(self, device_id: str, action: str, params: dict[str, Any]) -> Json:
        req = {
            "type": "command",
            "device_id": device_id,
            "action": action,
            "params": params,
        }
        # F8: the set_context dispatch pool may call this from multiple
        # worker threads concurrently (and concurrently with the main loop
        # thread's own manager RPC calls). `ManagerClient.call()` is
        # internally thread-safe, so no locking is needed here.
        return self._normalize_call_response(self._require_manager().call(req))

    def _call_process(self, process_id: str, action: str, params: dict[str, Any]) -> Json:
        # Process RPC: the action is the inner request `type` (e.g. mw.retune),
        # dispatched by the process's RPC namespace. Federated process ids are
        # forwarded transparently by the manager (route_process_rpc).
        req = {
            "type": "manager.processes.rpc",
            "process_id": process_id,
            "request": {"type": action, "params": params},
        }
        # See the thread-safety note in `_call_device`.
        return self._normalize_call_response(self._require_manager().call(req))

    def _get_process_telemetry(self, process_id: str, signal: str) -> dict[str, Any] | None:
        return self._require_manager().get_latest_process(process_id, signal)

    @staticmethod
    def _device_error_text(resp: Json) -> str:
        err = resp.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "").strip()
            message = str(err.get("message") or "").strip()
            if code and message:
                return f"{code}: {message}"
            if message:
                return message
            if code:
                return code
            return "unknown"
        if err is None:
            return "unknown"
        return str(err)

    @staticmethod
    def _is_transient_context_set_error(error_text: str) -> bool:
        text = str(error_text or "").strip().lower()
        if not text:
            return False
        return any(token in text for token in _STREAM_CONTEXT_SET_TRANSIENT_ERRORS)

    def _set_stream_context(
        self, device_id: str, stream: str, context_id: int, fields: dict[str, Any]
    ) -> None:
        params = {
            "stream": stream,
            "context_id": int(context_id),
            "fields": fields,
        }
        deadline = time.monotonic() + _STREAM_CONTEXT_SET_RETRY_DEADLINE_S
        backoff_s = _STREAM_CONTEXT_SET_INITIAL_BACKOFF_S
        attempts = 0
        while True:
            attempts += 1
            resp = self._call_device(device_id, "stream.context.set", params)
            if bool(resp.get("ok", False)):
                return
            error_text = self._device_error_text(resp)
            if not self._is_transient_context_set_error(error_text):
                raise RuntimeError(
                    f"stream.context.set failed for {device_id}/{stream}: {error_text}"
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "stream.context.set failed for "
                    f"{device_id}/{stream} after {attempts} attempts: {error_text}"
                )
            time.sleep(backoff_s)
            backoff_s = min(backoff_s * 2.0, _STREAM_CONTEXT_SET_MAX_BACKOFF_S)

    def _expect_streams(self, streams: list[tuple[str, str]], context_id: int) -> None:
        if not streams:
            return
        params = {
            "streams": [
                {"device_id": device_id, "stream": stream}
                for device_id, stream in streams
            ],
            "context_id": int(context_id),
            "strict": True,
        }
        resp = self._call_process("hdf_writer", "hdf.streams.expect", params)
        if not bool(resp.get("ok", False)):
            names = ", ".join(f"{device_id}/{stream}" for device_id, stream in streams)
            err = resp.get("error")
            if isinstance(err, dict) and err.get("code") == "hdf_not_writing":
                raise RuntimeError(
                    "the HDF writer is not writing a file, so the context for "
                    f"{names} cannot be recorded; start HDF recording before "
                    "running the sequence"
                )
            raise RuntimeError(
                f"the HDF writer refused the streams {names} "
                f"(hdf.streams.expect): {self._device_error_text(resp)}"
            )

    def _begin_set_context(
        self, streams: list[tuple[str, str]], context_id: int, fields: dict[str, Any]
    ) -> _SetContextDispatch:
        """Fan out a set_context step's RPCs concurrently (F8), off the tick
        thread, while preserving the expect-before-context-set ordering the
        HDF writer relies on.

        `hdf.streams.expect` is registered `strict=True`: if a device's
        `stream.context.set` acks and the device starts emitting samples
        under the new context before the writer has processed the expect
        call, the writer silently rejects those samples. The previous
        synchronous implementation got this ordering for free by running
        `_expect_streams` to completion before issuing any per-stream
        `stream.context.set` calls; that invariant has to be preserved here
        even though everything now runs off the tick thread.

        So per-stream `context_set` calls are NOT submitted up front.
        Instead, a single pool job runs `_expect_streams` to completion and
        only then submits the `context_set` calls (from that same worker
        thread, still off the tick thread) -- so no device can switch
        context before the writer expects it, and the sequencer's own
        thread never blocks either way. Each worker keeps using the
        existing bounded-retry/backoff logic in `_set_stream_context`
        unchanged. The returned handle is polled every tick via
        `_poll_set_context` until every call finishes.
        """
        if not streams:
            return _SetContextDispatch(calls=[])

        deadline = time.monotonic() + _SET_CONTEXT_DISPATCH_DEADLINE_S
        expect_handle = _SetContextCallHandle(kind="expect", device_id="", stream="")
        context_handles = [
            _SetContextCallHandle(kind="context_set", device_id=device_id, stream=stream)
            for device_id, stream in streams
        ]

        def _expect_then_dispatch_context_sets() -> None:
            self._expect_streams(streams, context_id)
            # Only reached if `_expect_streams` succeeded. Submitting here
            # (still inside the pool worker, not the tick thread) is what
            # keeps this non-blocking for the sequencer while still
            # guaranteeing every context_set is submitted strictly after
            # expect has completed.
            for handle, (device_id, stream) in zip(context_handles, streams, strict=True):
                handle.future = self._context_executor.submit(
                    self._set_stream_context, device_id, stream, context_id, fields
                )
                handle.future.add_done_callback(self._wakeup.ring)

        expect_handle.future = self._context_executor.submit(_expect_then_dispatch_context_sets)
        expect_handle.future.add_done_callback(self._wakeup.ring)
        return _SetContextDispatch(calls=[expect_handle, *context_handles], deadline=deadline)

    @staticmethod
    def _poll_set_context(dispatch: _SetContextDispatch, now: float) -> tuple[bool, str | None]:
        """Non-blocking poll of a set_context dispatch.

        Returns `(finished, error)`. Not finished until every call in the
        dispatch has completed -- preserving the "no advance until all
        streams ack" invariant of the previous synchronous implementation,
        just without blocking the tick thread while waiting. The `expect`
        call is checked first and in isolation: while it is still pending,
        the `context_set` handles legitimately have `future is None` (not
        yet submitted -- see `_begin_set_context`), so they must not be
        mistaken for a hung call.

        `dispatch.deadline` is a dispatch-wide safety net (F8#4): each call
        bounds its own retry loop internally, but a call still queued behind
        a saturated pool accrues wait time nothing else bounds, so this also
        fails the step once the overall deadline passes regardless of which
        calls are merely queued vs. actually stuck.
        """
        expect_call = next((call for call in dispatch.calls if call.kind == "expect"), None)
        if expect_call is not None:
            if expect_call.future is None or not expect_call.future.done():
                if now >= dispatch.deadline:
                    dispatch.cancel()
                    return True, "set_context dispatch timed out waiting for hdf.streams.expect"
                return False, None
            try:
                expect_call.future.result()
            except Exception as e:
                return True, str(e)

        context_calls = [call for call in dispatch.calls if call.kind != "expect"]
        pending = [call for call in context_calls if call.future is None or not call.future.done()]
        if pending:
            if now >= dispatch.deadline:
                dispatch.cancel()
                names = ", ".join(f"{call.device_id}/{call.stream}" for call in pending)
                return True, f"set_context dispatch timed out waiting for: {names}"
            return False, None
        for call in context_calls:
            assert call.future is not None
            try:
                call.future.result()
            except Exception as e:
                return True, str(e)
        return True, None

    def _get_telemetry(self, device_id: str, signal: str) -> dict[str, Any] | None:
        return self._require_manager().get_latest(device_id, signal)

    def _sequencer_capability_members(self) -> list[Any]:
        members = [
            method(
                "sequencer.load",
                params=[
                    param("path", required=False, default=None, annotation="str"),
                    param("text", required=False, default=None, annotation="str"),
                ],
                doc="Load sequence YAML (path or text).",
            ),
            method(
                "sequencer.validate",
                params=[
                    param("path", required=False, default=None, annotation="str"),
                    param("text", required=False, default=None, annotation="str"),
                ],
                doc="Validate sequence YAML without loading it.",
            ),
            method(
                "sequencer.preflight",
                params=[
                    param("path", required=False, default=None, annotation="str"),
                    param("text", required=False, default=None, annotation="str"),
                ],
                doc="Run runtime preflight checks on sequence YAML (without loading).",
            ),
            method(
                "sequencer.start",
                params=[
                    param(
                        "sequence_id",
                        required=False,
                        default=None,
                        annotation="str",
                    ),
                    param(
                        "repeat_count",
                        required=False,
                        default=None,
                        annotation="int",
                    ),
                    param(
                        "continuous",
                        required=False,
                        default=False,
                        annotation="bool",
                    ),
                    param(
                        "vars_override",
                        required=False,
                        default=None,
                        annotation="dict",
                    ),
                    param(
                        "adaptive",
                        required=False,
                        default=None,
                        annotation="dict",
                    ),
                ],
                doc="Start the loaded sequence.",
            ),
            method(
                "sequencer.pause",
                params=[
                    param("reason", required=False, default=None, annotation="str"),
                    param("source", required=False, default=None, annotation="str"),
                    param("trigger", required=False, default=None, annotation="dict"),
                ],
                doc="Pause sequence execution. reason/source/trigger say who paused and why.",
            ),
            method(
                "sequencer.resume",
                params=[param("source", required=False, default=None, annotation="str")],
                doc="Resume sequence execution.",
            ),
            method(
                "sequencer.stop",
                params=[
                    param("reason", required=False, default=None, annotation="str"),
                    param("source", required=False, default=None, annotation="str"),
                ],
                doc="Stop sequence execution.",
            ),
            method(
                "sequencer.run_events",
                params=None,
                doc="Events of the current or last run (pauses, failures, warnings) with their steps.",
            ),
            method(
                "sequencer.resolve_vars",
                params=[
                    param("text", required=False, default=None, annotation="str"),
                    param("vars_override", required=False, default=None, annotation="dict"),
                    param("expressions", required=False, default=None, annotation="list"),
                ],
                doc=(
                    "Resolve vars (of the YAML text, or the loaded sequence) with "
                    "overrides applied, and evaluate template expressions against them."
                ),
            ),
            method(
                "sequencer.plan",
                params=[
                    param("vars_override", required=False, default=None, annotation="dict"),
                ],
                doc=(
                    "How often each step of the loaded sequence runs, with how sure "
                    "each count is; during a run also runs so far and mean step time."
                ),
            ),
            method("sequencer.status", params=None, doc="Get sequencer status."),
            method(
                "sequencer.library.list",
                params=None,
                doc="List configured sequence library entries.",
            ),
            method(
                "sequencer.library.reload",
                params=None,
                doc="Reload sequence library manifest and entries.",
            ),
            method(
                "sequencer.library.load",
                params=[
                    param(
                        "sequence_id",
                        required=True,
                        default=None,
                        annotation="str",
                    )
                ],
                doc="Load a sequence from the configured library by id.",
            ),
            method(
                "sequencer.library.form",
                params=[
                    param(
                        "sequence_id",
                        required=True,
                        default=None,
                        annotation="str",
                    )
                ],
                doc="A library sequence's run form and vars, without loading it.",
            ),
            method(
                "sequencer.adaptive.status",
                params=None,
                doc="Get saved adaptive study state.",
            ),
            method(
                "sequencer.adaptive.clear",
                params=[
                    param(
                        "study_id",
                        required=True,
                        default=None,
                        annotation="str",
                    )
                ],
                doc="Clear saved adaptive study state for one study id.",
            ),
            method(
                "sequencer.adaptive.clear_all",
                params=None,
                doc="Clear all saved adaptive study state.",
            ),
            method(
                "sequencer.loaded_yaml",
                params=None,
                doc="Get currently loaded sequence YAML text and source.",
            ),
        ]
        return self._with_common_capabilities(members)

    def _rpc_sequencer_capabilities(self, req: Json) -> Json:
        return self.rpc_ok(req, result=capabilities_payload(self._sequencer_capability_members()))

    def _rpc_sequencer_status(self, req: Json) -> Json:
        result = self._runtime.status()
        result["loaded"] = self._runtime.is_loaded
        result["context_columns"] = self._context_columns
        result["loaded_source"] = self._loaded_sequence_source
        result["loaded_source_kind"] = self._loaded_sequence_source_kind
        result["loaded_revision"] = self._loaded_revision
        result["active_sequence_id"] = self._active_sequence_id
        result["sequence_library_configured"] = bool(self._sequence_library_path)
        result["sequence_library_path"] = self._sequence_library_path
        result["sequence_library_error"] = self._sequence_library_error
        result["sequence_library_warnings"] = list(self._sequence_library_warnings)
        result["autoload_error"] = self._autoload_error
        result["autoload_error_ts_wall"] = self._autoload_error_ts_wall
        result["autoload_error_source"] = self._autoload_error_source
        return self.rpc_ok(req, result=result)

    def _rpc_sequencer_adaptive_status(self, req: Json) -> Json:
        return self.rpc_ok(req, result=self._runtime.adaptive_status())

    def _rpc_sequencer_adaptive_clear(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        study_id = str(params.get("study_id", "")).strip()
        if not study_id:
            return self.rpc_err(req, code="missing_study_id")
        return self.rpc_ok(
            req,
            result={
                "cleared": int(self._runtime.clear_adaptive_studies(study_id=study_id)),
                "study_id": study_id,
            },
        )

    def _rpc_sequencer_adaptive_clear_all(self, req: Json) -> Json:
        return self.rpc_ok(
            req, result={"cleared": int(self._runtime.clear_adaptive_studies())}
        )

    def _rpc_sequencer_loaded_yaml(self, req: Json) -> Json:
        reload_kind = self._loaded_yaml_reload_kind()
        return self.rpc_ok(
            req,
            result={
                "loaded": self._runtime.is_loaded,
                "source": self._loaded_sequence_source,
                "source_kind": self._loaded_sequence_source_kind,
                "active_sequence_id": self._active_sequence_id,
                "text": self._loaded_sequence_text,
                "revision": self._loaded_revision,
                "run_id": self._loaded_sequence_run_id,
                "reloadable": reload_kind is not None,
                "reload_kind": reload_kind,
            },
        )

    def _loaded_yaml_reload_kind(self) -> str | None:
        if self._active_sequence_id:
            return "library"
        if self._loaded_sequence_source and self._loaded_sequence_source_kind in {
            "autoload_path",
            "path",
        }:
            return "path"
        return None

    def _rpc_sequencer_load(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        path = params.get("path")
        text = params.get("text")
        source = "sequence_yaml"
        if path:
            source = str(path)
            try:
                seq_text = Path(str(path)).read_text(encoding="utf-8")
            except Exception as e:
                self._publish_lifecycle_event(
                    event="load_failed",
                    ok=False,
                    source="rpc",
                    message=str(e),
                    payload={"loaded_source": source},
                )
                return self.rpc_err(req, code="read_failed", message=str(e))
        elif text:
            seq_text = str(text)
        else:
            self._publish_lifecycle_event(
                event="load_failed",
                ok=False,
                source="rpc",
                message="missing_yaml",
                payload={"loaded_source": source},
            )
            return self.rpc_err(req, code="missing_yaml")

        ok, spec, diagnostics = self._load_sequence_text(text=seq_text, source=source)
        if not ok or spec is None:
            first = diagnostics[0] if diagnostics else {}
            message = str(first.get("message", "sequence validation failed"))
            self._publish_lifecycle_event(
                event="load_failed",
                ok=False,
                source="rpc",
                message=message,
                payload={"diagnostics": diagnostics, "loaded_source": source},
            )
            return self.rpc_err(
                req,
                code="invalid_sequence",
                message=message,
                extra={"diagnostics": diagnostics},
            )

        source_kind = "path" if path else "rpc"
        self._set_loaded_sequence(
            spec=spec,
            text=seq_text,
            source=source,
            source_kind=source_kind,
            active_sequence_id=None,
        )
        self._publish_lifecycle_event(
            event="load_ok",
            ok=True,
            source="rpc",
            message="sequence loaded",
            payload={
                "loaded_source": source,
                "context_columns": self._context_columns,
            },
        )
        return self.rpc_ok(req, result={"status": "loaded"})

    def _rpc_sequencer_validate(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        path = params.get("path")
        text = params.get("text")
        source = "sequence_yaml"
        if path:
            source = str(path)
            try:
                seq_text = Path(str(path)).read_text(encoding="utf-8")
            except Exception as e:
                return self.rpc_err(req, code="read_failed", message=str(e))
        elif text:
            seq_text = str(text)
        else:
            return self.rpc_err(req, code="missing_yaml")
        ok, _spec, diagnostics = self._load_sequence_text(text=seq_text, source=source)
        return self.rpc_ok(
            req, result={"valid": bool(ok), "diagnostics": diagnostics}
        )

    def _rpc_sequencer_preflight(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        path = params.get("path")
        text = params.get("text")
        source = "sequence_yaml"
        if path:
            source = str(path)
            try:
                seq_text = Path(str(path)).read_text(encoding="utf-8")
            except Exception as e:
                return self.rpc_err(req, code="read_failed", message=str(e))
        elif text:
            seq_text = str(text)
        else:
            return self.rpc_err(req, code="missing_yaml")
        ok, spec, diagnostics = self._load_sequence_text(text=seq_text, source=source)
        all_diagnostics = list(diagnostics)
        if ok and isinstance(spec, SequenceSpec):
            all_diagnostics.extend(
                self._preflight_sequence_spec(spec, text=seq_text)
            )
        valid = bool(ok) and not self._preflight_has_errors(all_diagnostics)
        return self.rpc_ok(
            req,
            result={
                "valid": valid,
                "diagnostics": all_diagnostics,
                "summary": self._preflight_summary(all_diagnostics),
            },
        )

    def _rpc_sequencer_library_list(self, req: Json) -> Json:
        return self.rpc_ok(req, result=self._library_list_payload())

    def _rpc_sequencer_library_reload(self, req: Json) -> Json:
        if not self._sequence_library_path:
            return self.rpc_err(
                req,
                code="library_not_configured",
                message="sequencer sequence_library_path is not configured",
            )
        if not self._load_sequence_library(initial=False):
            return self.rpc_err(
                req,
                code="library_reload_failed",
                message=self._sequence_library_error or "sequence library reload failed",
            )
        return self.rpc_ok(req, result=self._library_list_payload())

    def _rpc_sequencer_library_form(self, req: Json) -> Json:
        """A library sequence's run form and vars, without loading it.

        The UI shows the form for any library sequence; its Start passes the
        same `sequence_id` to `sequencer.start`, which loads it then."""
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        sequence_id = str(params.get("sequence_id", "")).strip()
        if not sequence_id:
            return self.rpc_err(req, code="missing_sequence_id")
        if self._sequence_library is None:
            return self.rpc_err(
                req,
                code="library_not_configured",
                message="sequencer sequence library is not configured",
            )
        try:
            entry = self._sequence_library.get_entry(sequence_id)
        except KeyError as e:
            return self.rpc_err(req, code="unknown_sequence_id", message=str(e))
        if entry.spec.form is None:
            return self.rpc_err(
                req, code="no_form", message=f"sequence {sequence_id!r} has no form"
            )
        return self.rpc_ok(
            req,
            result={
                "sequence_id": sequence_id,
                "label": entry.label,
                "form": entry.spec.form,
                "vars": entry.spec.vars,
            },
        )

    def _rpc_sequencer_library_load(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        sequence_id = str(params.get("sequence_id", "")).strip()
        if not sequence_id:
            return self.rpc_err(req, code="missing_sequence_id")
        if self._sequence_library is None:
            return self.rpc_err(
                req,
                code="library_not_configured",
                message="sequencer sequence library is not configured",
            )
        try:
            entry = self._sequence_library.get_entry(sequence_id)
            self._set_loaded_sequence_from_library_entry(entry)
        except KeyError as e:
            return self.rpc_err(req, code="unknown_sequence_id", message=str(e))
        except Exception as e:
            self._publish_lifecycle_event(
                event="load_failed",
                ok=False,
                source="rpc",
                message=str(e),
                payload={"active_sequence_id": sequence_id},
            )
            return self.rpc_err(req, code="load_failed", message=str(e))
        self._publish_lifecycle_event(
            event="load_ok",
            ok=True,
            source="rpc",
            message="sequence loaded from library",
            payload={
                "active_sequence_id": sequence_id,
                "loaded_source": entry.path,
                "context_columns": self._context_columns,
            },
        )
        return self.rpc_ok(
            req, result={"status": "loaded", "active_sequence_id": sequence_id}
        )

    def _check_devices_connected_walk_steps(
        self,
        *,
        steps: list[Step],
        env: dict[str, Any],
        device_ids: set[str],
    ) -> None:
        for step in steps:
            if getattr(step, "disabled", False):
                continue
            self._check_devices_connected_walk_step(
                step=step, env=env, device_ids=device_ids
            )

    def _check_devices_connected_scan_value(
        self, *, value: Any, env: dict[str, Any], device_ids: set[str]
    ) -> None:
        # Mirrors `_preflight_scan_value_sources_mapping`'s recognition of
        # embedded `telemetry`/`call` source dicts (used inside wait_until
        # conditions and adaptive.observe expressions), but -- unlike
        # preflight -- renders against the final resolved vars (known only
        # after `runtime.start()`) instead of a simulated preflight env.
        try:
            rendered = render_templates(value, env)
        except Exception:
            return
        if isinstance(rendered, list):
            for item in rendered:
                self._check_devices_connected_scan_value(
                    value=item, env=env, device_ids=device_ids
                )
            return
        if not isinstance(rendered, dict):
            return
        telemetry_spec = rendered.get("telemetry")
        if isinstance(telemetry_spec, dict) and not telemetry_spec.get("process"):
            self._check_devices_connected_add(
                telemetry_spec.get("device"), env=env, device_ids=device_ids
            )
        call_spec = rendered.get("call")
        if isinstance(call_spec, dict) and not call_spec.get("process"):
            self._check_devices_connected_add(
                call_spec.get("device"), env=env, device_ids=device_ids
            )
        for nested in rendered.values():
            self._check_devices_connected_scan_value(
                value=nested, env=env, device_ids=device_ids
            )

    def _check_devices_connected_add(
        self, raw_device: Any, *, env: dict[str, Any], device_ids: set[str]
    ) -> None:
        if raw_device is None:
            return
        try:
            rendered = render_templates(raw_device, env)
        except Exception:
            return
        device_id = str(rendered or "").strip()
        if device_id:
            device_ids.add(device_id)

    def _dc_walk_call(self, step: CallStep, env: dict[str, Any], device_ids: set[str]) -> None:
        if not step.process:
            self._check_devices_connected_add(step.device, env=env, device_ids=device_ids)
        self._check_devices_connected_scan_value(value=step.params, env=env, device_ids=device_ids)

    def _dc_walk_set(self, step: SetStep, env: dict[str, Any], device_ids: set[str]) -> None:
        self._check_devices_connected_add(step.device, env=env, device_ids=device_ids)
        self._check_devices_connected_scan_value(value=step.value, env=env, device_ids=device_ids)

    def _dc_walk_set_context(
        self, step: SetContextStep, env: dict[str, Any], device_ids: set[str]
    ) -> None:
        try:
            streams = render_templates(step.streams, env)
        except Exception:
            streams = step.streams
        if isinstance(streams, list):
            for item in streams:
                if isinstance(item, dict):
                    self._check_devices_connected_add(
                        item.get("device"), env=env, device_ids=device_ids
                    )
                elif isinstance(item, str):
                    raw = item.strip()
                    if "." in raw:
                        device_ids.add(raw.split(".", 1)[0])
                    elif "/" in raw:
                        device_ids.add(raw.split("/", 1)[0])
        self._check_devices_connected_scan_value(value=step.fields, env=env, device_ids=device_ids)

    def _dc_walk_wait_until(
        self, step: WaitUntilStep, env: dict[str, Any], device_ids: set[str]
    ) -> None:
        self._check_devices_connected_scan_value(value=step.raw, env=env, device_ids=device_ids)

    def _dc_walk_assign(self, step: AssignStep, env: dict[str, Any], device_ids: set[str]) -> None:
        self._check_devices_connected_scan_value(value=step.values, env=env, device_ids=device_ids)

    def _dc_walk_body_only(self, step: Any, env: dict[str, Any], device_ids: set[str]) -> None:
        self._check_devices_connected_walk_steps(steps=step.body, env=env, device_ids=device_ids)

    def _dc_walk_if(self, step: IfStep, env: dict[str, Any], device_ids: set[str]) -> None:
        self._check_devices_connected_scan_value(value=step.condition, env=env, device_ids=device_ids)
        self._check_devices_connected_walk_steps(steps=step.then_steps, env=env, device_ids=device_ids)
        self._check_devices_connected_walk_steps(
            steps=step.else_steps or [], env=env, device_ids=device_ids
        )

    def _dc_walk_while(self, step: WhileStep, env: dict[str, Any], device_ids: set[str]) -> None:
        self._check_devices_connected_scan_value(value=step.condition, env=env, device_ids=device_ids)
        self._check_devices_connected_walk_steps(steps=step.body, env=env, device_ids=device_ids)

    def _dc_walk_try(self, step: TryStep, env: dict[str, Any], device_ids: set[str]) -> None:
        self._check_devices_connected_walk_steps(steps=step.body, env=env, device_ids=device_ids)
        self._check_devices_connected_walk_steps(
            steps=step.finally_steps, env=env, device_ids=device_ids
        )

    def _dc_walk_adaptive(self, step: AdaptiveStep, env: dict[str, Any], device_ids: set[str]) -> None:
        self._check_devices_connected_scan_value(value=step.observe, env=env, device_ids=device_ids)
        self._check_devices_connected_walk_steps(steps=step.body, env=env, device_ids=device_ids)

    # Dispatch table for `_check_devices_connected_walk_step`, replacing a
    # long isinstance if/elif chain (which tripped the ruff C901 complexity
    # guard) with O(1) lookup by step type. SleepStep, PauseStep, UseStep are
    # intentionally absent -- no device references to collect (UseStep
    # expands into a different SequenceSpec's own step tree, resolved
    # dynamically by the runtime via `resolve_use`, out of scope for this
    # static, parse-tree-only check).
    _DEVICE_CHECK_STEP_HANDLERS: dict[type, Any] = {
        CallStep: _dc_walk_call,
        SetStep: _dc_walk_set,
        SetContextStep: _dc_walk_set_context,
        WaitUntilStep: _dc_walk_wait_until,
        AssignStep: _dc_walk_assign,
        ForStep: _dc_walk_body_only,
        RepeatStep: _dc_walk_body_only,
        AtomicStep: _dc_walk_body_only,
        ParallelStep: _dc_walk_body_only,
        IfStep: _dc_walk_if,
        WhileStep: _dc_walk_while,
        TryStep: _dc_walk_try,
        AdaptiveStep: _dc_walk_adaptive,
    }

    def _check_devices_connected_walk_step(
        self, *, step: Step, env: dict[str, Any], device_ids: set[str]
    ) -> None:
        handler = self._DEVICE_CHECK_STEP_HANDLERS.get(type(step))
        if handler is not None:
            handler(self, step, env, device_ids)

    def _check_devices_connected(
        self, spec: SequenceSpec, resolved_vars: dict[str, Any]
    ) -> list[str]:
        env = dict(resolved_vars)
        env["vars"] = to_attrdict(resolved_vars)
        device_ids: set[str] = set()
        self._check_devices_connected_walk_steps(
            steps=spec.steps, env=env, device_ids=device_ids
        )
        if not device_ids:
            return []
        resp = self._require_manager().call({"type": "device.list_status"})
        status_by_device: dict[str, dict[str, Any]] = {}
        if isinstance(resp, dict):
            result = resp.get("result")
            if isinstance(result, list):
                for item in result:
                    if not isinstance(item, dict):
                        continue
                    device_id = str(item.get("device_id", "")).strip()
                    if device_id:
                        status_by_device[device_id] = item
        problems = (
            _device_start_problem(device_id, status_by_device)
            for device_id in sorted(device_ids)
        )
        return [problem for problem in problems if problem is not None]

    def _check_start_preconditions(self, req: Json) -> Json | None:
        # Called from `_rpc_sequencer_start` right after `runtime.start()`
        # resolves final vars and moves the runtime to RUNNING but before it
        # executes any step -- the first `tick()` only happens later in this
        # process's own `run()` loop. That leaves a safe synchronous window,
        # before any physical action has occurred, to check the two
        # `requires:` preconditions below. At this point (zero ticks
        # executed) `runtime.fail()` cleanly aborts to ERROR with no pending
        # finally/on_exit unwind work -- the injected watchdog.enable calls
        # (from `_apply_watchdog_gate`) never ran either, so there is
        # nothing to undo. Returns an rpc_err response if a precondition
        # failed (runtime.fail() already called), else None.
        spec = getattr(self, "_loaded_sequence_spec", None)
        if spec is None:
            return None
        if spec.require_hdf_writing:
            resp = self._call_process("hdf_writer", "hdf.status", {})
            result = resp.get("result") if isinstance(resp, dict) else None
            writing_active = bool(result.get("writing_active")) if isinstance(result, dict) else False
            if not writing_active:
                reason = "requires.hdf_writing: hdf_writer is not currently writing"
                self._runtime.fail(reason)
                return self.rpc_err(req, code="start_failed", message=reason)
        missing = self._check_devices_connected(spec, self._runtime.status()["vars"])
        if missing:
            reason = f"devices not connected: {', '.join(missing)}"
            self._runtime.fail(reason)
            return self.rpc_err(req, code="start_failed", message=reason)
        return None

    def _rpc_sequencer_start(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        # A start with `sequence_id` loads that sequence first; if the start
        # then fails, the sequence loaded before it is put back.
        previous: dict[str, Any] | None = None
        try:
            adaptive = params.get("adaptive")
            adaptive_overrides = adaptive if isinstance(adaptive, dict) else None
            if adaptive is not None and adaptive_overrides is None:
                raise TypeError("sequencer.start params.adaptive must be a dict")
            sequence_id = params.get("sequence_id")
            sequence_id_text = str(sequence_id).strip() if sequence_id is not None else ""
            if sequence_id_text:
                if self._sequence_library is None:
                    raise RuntimeError(
                        "sequencer.start sequence_id requires configured sequence library"
                    )
                entry = self._sequence_library.get_entry(sequence_id_text)
                previous = self._loaded_sequence_snapshot()
                self._set_loaded_sequence_from_library_entry(entry)
            repeat_count = params.get("repeat_count")
            continuous_raw = params.get("continuous", False)
            if isinstance(continuous_raw, bool):
                continuous = continuous_raw
            elif continuous_raw is None:
                continuous = False
            else:
                raise TypeError("sequencer.start params.continuous must be a bool")
            vars_override_raw = params.get("vars_override")
            vars_override = vars_override_raw if isinstance(vars_override_raw, dict) else None
            if vars_override_raw is not None and vars_override is None:
                raise TypeError("sequencer.start params.vars_override must be a dict")
            self._runtime.start(
                adaptive=adaptive_overrides,
                repeat_count=repeat_count,
                continuous=continuous,
                vars_override=vars_override,
            )
            self._last_progress_event_signature = None
            self._last_progress_event_mono = 0.0
            failure = self._check_start_preconditions(req)
            if failure is not None:
                self._restore_loaded_sequence(previous)
                return failure
        except Exception as e:
            self._restore_loaded_sequence(previous)
            self._publish_lifecycle_event(
                event="start",
                ok=False,
                source="rpc",
                message=str(e),
            )
            return self.rpc_err(req, code="start_failed", message=str(e))
        run_status = self._runtime.status()
        run_id = run_status.get("run_id")
        self._loaded_sequence_run_id = run_id
        # The HDF writer stores this payload with the run. `vars_override` is
        # applied at start and is not in the loaded YAML it snapshots, so the
        # overrides and the vars they produced are recorded here.
        self._publish_lifecycle_event(
            event="start",
            ok=True,
            source="rpc",
            message="sequencer started",
            payload={
                "run_id": run_id,
                "active_sequence_id": self._active_sequence_id,
                "loaded_source": self._loaded_sequence_source,
                "context_columns": self._context_columns,
                "vars_override": run_status.get("vars_override") or {},
                "vars": run_status.get("vars") or {},
            },
        )
        return self.rpc_ok(req, result={"status": "running"})

    @staticmethod
    def _control_params(req: Json) -> Json:
        """Optional `reason`/`source`/`trigger` on pause/resume/stop."""
        params = req.get("params") or {}
        return params if isinstance(params, dict) else {}

    def _rpc_sequencer_pause(self, req: Json) -> Json:
        params = self._control_params(req)
        try:
            self._runtime.request_pause(
                reason=params.get("reason"),
                source=params.get("source"),
                trigger=params.get("trigger"),
            )
        except Exception as e:
            self._publish_lifecycle_event(
                event="pause",
                ok=False,
                source="rpc",
                message=str(e),
            )
            return self.rpc_err(req, code="pause_failed", message=str(e))
        self._publish_lifecycle_event(
            event="pause",
            ok=True,
            source="rpc",
            message="pause requested",
        )
        return self.rpc_ok(req, result={"status": "pause_requested"})

    def _rpc_sequencer_resume(self, req: Json) -> Json:
        params = self._control_params(req)
        try:
            self._runtime.resume(source=params.get("source"))
        except Exception as e:
            self._publish_lifecycle_event(
                event="resume",
                ok=False,
                source="rpc",
                message=str(e),
            )
            return self.rpc_err(req, code="resume_failed", message=str(e))
        self._publish_lifecycle_event(
            event="resume",
            ok=True,
            source="rpc",
            message="sequencer resumed",
        )
        return self.rpc_ok(req, result={"status": "running"})

    def _rpc_sequencer_stop(self, req: Json) -> Json:
        params = self._control_params(req)
        try:
            self._runtime.request_stop(
                reason=params.get("reason"),
                source=params.get("source"),
            )
        except Exception as e:
            self._publish_lifecycle_event(
                event="stop",
                ok=False,
                source="rpc",
                message=str(e),
            )
            return self.rpc_err(req, code="stop_failed", message=str(e))
        self._publish_lifecycle_event(
            event="stop",
            ok=True,
            source="rpc",
            message="stop requested",
        )
        return self.rpc_ok(req, result={"status": "stop_requested"})

    def _rpc_sequencer_run_events(self, req: Json) -> Json:
        return self.rpc_ok(req, result=self._runtime.run_events())

    def _resolve_vars_source(self, text: Any) -> tuple[dict[str, Any] | None, str | None]:
        """Raw vars from YAML text (or the loaded sequence), or an error message."""
        if text is None:
            return self._runtime.base_vars, None
        try:
            raw = load_yaml_text(str(text), source="sequence_yaml", yaml12_floats=True)
        except Exception as e:
            return None, str(getattr(e, "detail", None) or e)
        raw_vars = raw.get("vars") if isinstance(raw, dict) else None
        return (dict(raw_vars) if isinstance(raw_vars, dict) else {}), None

    def _rpc_sequencer_resolve_vars(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        overrides = params.get("vars_override") or {}
        expressions = params.get("expressions") or []
        if not isinstance(overrides, dict) or not isinstance(expressions, list):
            return self.rpc_invalid_params(req)
        raw_vars, error = self._resolve_vars_source(params.get("text"))
        if raw_vars is None:
            return self.rpc_err(req, code="invalid_yaml", message=str(error))
        # Keys as sequencer.start reads them.
        override_map = {str(k).strip(): v for k, v in overrides.items()}
        applied = {k: v for k, v in override_map.items() if k in raw_vars}
        resolved = resolve_vars({**raw_vars, **applied})
        runtime_vars, errors = unresolved_vars(resolved)
        # Values without the overrides, where they differ ("YAML: 20").
        base = resolve_vars(raw_vars) if applied else resolved
        formulas = {
            str(k): formula_text(v) for k, v in raw_vars.items() if contains_template(v)
        }
        return self.rpc_ok(
            req,
            result={
                "vars": json_safe(resolved),
                "base_vars": json_safe(
                    {k: v for k, v in base.items() if json_safe(resolved.get(k)) != json_safe(v)}
                ),
                "formulas": formulas,
                "derived": sorted(formulas),
                "overridden": sorted(applied),
                "unknown_overrides": sorted(k for k in override_map if k not in raw_vars),
                "runtime_vars": runtime_vars,
                "errors": errors,
                "expressions": evaluate_expressions(
                    [e for e in expressions if isinstance(e, str)], resolved
                ),
            },
        )

    def _rpc_sequencer_plan(self, req: Json) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        overrides = params.get("vars_override") or {}
        if not isinstance(overrides, dict):
            return self.rpc_invalid_params(req, message="vars_override must be a dict")
        if not self._runtime.is_loaded:
            return self.rpc_err(req, code="not_loaded", message="no sequence loaded")
        result = self._runtime.plan(vars_override=overrides)
        result["loaded_source"] = self._loaded_sequence_source
        result["loaded_revision"] = self._loaded_revision
        return self.rpc_ok(req, result=json_safe(result))

    def _build_rpc_registry(self) -> RpcDispatchRegistry:
        handlers = {
            "process.capabilities": self._rpc_sequencer_capabilities,
            "sequencer.status": self._rpc_sequencer_status,
            "sequencer.adaptive.status": self._rpc_sequencer_adaptive_status,
            "sequencer.adaptive.clear": self._rpc_sequencer_adaptive_clear,
            "sequencer.adaptive.clear_all": self._rpc_sequencer_adaptive_clear_all,
            "sequencer.loaded_yaml": self._rpc_sequencer_loaded_yaml,
            "sequencer.load": self._rpc_sequencer_load,
            "sequencer.validate": self._rpc_sequencer_validate,
            "sequencer.preflight": self._rpc_sequencer_preflight,
            "sequencer.library.list": self._rpc_sequencer_library_list,
            "sequencer.library.reload": self._rpc_sequencer_library_reload,
            "sequencer.library.load": self._rpc_sequencer_library_load,
            "sequencer.library.form": self._rpc_sequencer_library_form,
            "sequencer.start": self._rpc_sequencer_start,
            "sequencer.pause": self._rpc_sequencer_pause,
            "sequencer.resume": self._rpc_sequencer_resume,
            "sequencer.stop": self._rpc_sequencer_stop,
            "sequencer.run_events": self._rpc_sequencer_run_events,
            "sequencer.resolve_vars": self._rpc_sequencer_resolve_vars,
            "sequencer.plan": self._rpc_sequencer_plan,
        }
        return RpcDispatchRegistry(
            handlers=handlers,
            aliases={
                "sequencer.run": "sequencer.start",
                "sequencer.get_status": "sequencer.status",
                "sequencer.get_loaded_yaml": "sequencer.loaded_yaml",
                "sequencer.library.get": "sequencer.library.load",
                "sequencer.clear_adaptive": "sequencer.adaptive.clear",
                "sequencer.clear_all_adaptive": "sequencer.adaptive.clear_all",
            },
        )

    def _handle_rpc(self, req: Json) -> Json:
        common = self._handle_common_rpc(req)
        if common is not None:
            return common
        if not hasattr(self, "_rpc_registry"):
            self._rpc_registry = self._build_rpc_registry()
        dispatched = self._rpc_registry.dispatch_with_canonical(req)
        if dispatched is not None:
            return dispatched
        return self.rpc_unknown(req)

    def _handle_rpc_legacy(self, req: Json) -> Json:
        return self.rpc_unknown(req)

    def run(self) -> None:
        # `poll_timeout_ms` is normally the fixed 50 ms RPC/telemetry poll
        # ceiling. `SequencerRuntime.tick()` returns True when it stopped
        # early solely because its per-tick step/time budget (F5) was
        # exhausted while more step work is immediately runnable (no
        # sleep/wait/pause/stop/error is blocking progress). In that case the
        # *next* poll must not block for the full ceiling - there may be
        # nothing to wake it - or a sleepless scan's throughput collapses to
        # a few percent duty cycle (poll ceiling >> per-tick compute time).
        # Use a zero timeout (non-blocking poll) on that next iteration so
        # tick() gets to resume immediately, while still opportunistically
        # draining any RPC/telemetry that happens to already be queued.
        #
        # When tick() reports no pending step work, fall back to F15's
        # deadline-aware `next_poll_timeout_ms()` instead of the flat 50 ms
        # ceiling: it shortens the poll when a `sleep`/`wait_until`/adaptive-
        # observe deadline is due sooner, and returns the ceiling when the
        # runtime is genuinely idle. F5's non-blocking signal takes priority
        # over F15's timeout - a pending-work tick must never be quantized onto
        # a (possibly long) idle deadline.
        poll_timeout_ms = 50
        try:
            while True:
                events = self._poll_and_drain(poll_timeout_ms)
                # Before tick() looks at the results: a call that finishes
                # after this rings again.
                self._wakeup.drain()
                self._drain_external_fault_logs(events)
                self._drain_analysis_outputs(events)
                self._flush_pending_logs(max_items=8)
                more_work_pending = self._runtime.tick()
                poll_timeout_ms = (
                    0
                    if more_work_pending
                    else self._runtime.next_poll_timeout_ms(ceiling_ms=50)
                )
                self._maybe_publish_progress_event()
                if self._runtime.state == "ERROR" and not self._last_error_sent:
                    status = self._runtime.status()
                    error_detail = status.get("error_detail")
                    formatted_error = (
                        error_detail.get("formatted")
                        if isinstance(error_detail, dict)
                        else None
                    )
                    err_message = str(formatted_error or status.get("error") or "sequencer error")
                    self._publish_lifecycle_event(
                        event="error",
                        ok=False,
                        source="runtime",
                        message=err_message,
                    )
                    self._publish_log(
                        severity="error",
                        message=err_message,
                        details={
                            "run_id": status.get("run_id"),
                            "error_detail": error_detail,
                        },
                    )
                    self._last_error_sent = True
                if self._runtime.state in {"IDLE", "RUNNING", "PAUSED", "STOPPED"}:
                    self._last_error_sent = False
        finally:
            try:
                self._analysis_sub.close(0)
            except Exception:
                pass
            try:
                self._log_sub.close(0)
            except Exception:
                pass
            self.close()

    def _drain_external_fault_logs(self, events: dict[Any, int]) -> None:
        if not (int(events.get(self._log_sub, 0)) & zmq.POLLIN):
            return
        while True:
            try:
                _topic_b, payload_b = self._log_sub.recv_multipart(flags=zmq.NOBLOCK)
            except zmq.Again:
                break
            except Exception:
                break
            payload = safe_json_loads(payload_b)
            if not isinstance(payload, dict):
                continue
            if self._runtime.state != "RUNNING":
                continue
            should_fail, reason = _should_trigger_external_sequencer_fault(payload)
            if not should_fail or not reason:
                self._note_external_warning(payload)
                continue
            self._runtime.fail(reason)
            self._publish_lifecycle_event(
                event="error",
                ok=False,
                source="external_trigger",
                message=reason,
                payload={
                    "topic": payload.get("topic"),
                    "source_kind": payload.get("source_kind"),
                    "source_id": payload.get("source_id"),
                    "process_id": payload.get("process_id"),
                    "device_id": payload.get("device_id"),
                    "severity": payload.get("severity"),
                },
            )
            self._publish_log(
                severity="error",
                message=reason,
            )
            self._last_error_sent = True
            break

    def _note_external_warning(self, payload: Json) -> None:
        """Keep another source's warning/error in the run's event log; it did
        not stop the run. Our own logs are skipped."""
        severity = _normalize_log_severity(payload.get("severity"))
        if severity not in _EXTERNAL_FAULT_SEVERITIES:
            return
        source_id = str(payload.get("source_id") or payload.get("process_id") or "").strip()
        if not source_id or source_id == self._process_id:
            return
        source_kind = str(payload.get("source_kind") or "").strip() or "process"
        message = str(payload.get("message") or payload.get("topic") or "").strip()
        if not message:
            return
        self._runtime.note_external_log(
            severity="error" if severity == "critical" else severity,
            message=message,
            source=f"{source_kind}:{source_id}",
        )

    def _drain_analysis_outputs(self, events: dict[Any, int]) -> None:
        if not (int(events.get(self._analysis_sub, 0)) & zmq.POLLIN):
            return
        while True:
            try:
                _topic_b, payload_b = self._analysis_sub.recv_multipart(flags=zmq.NOBLOCK)
            except zmq.Again:
                break
            except Exception:
                break
            payload = safe_json_loads(payload_b)
            if not isinstance(payload, dict):
                continue
            self._runtime.record_analysis_output(payload)

    def _publish_log(
        self, *, severity: str, message: str, details: Json | None = None
    ) -> None:
        log_context: Json = {"process_id": self._process_id}
        if details:
            log_context.update(details)
        payload = {
            "version": 1,
            "severity": severity,
            "topic": "sequencer",
            "source_kind": "process",
            "source_id": self._process_id,
            "device_id": None,
            "process_id": self._process_id,
            "message": message,
            "payload_json": json.dumps(log_context),
            "ts": {"t_wall": time.time(), "t_mono": time.monotonic()},
        }
        if self._try_publish_log_payload(payload):
            return
        normalized_severity = str(severity).strip().lower()
        if normalized_severity in {"error", "critical"}:
            self._emit_stderr_fallback(severity=severity, message=message)
            return
        self._queue_log_payload(payload)

    def _publish_lifecycle_event(
        self,
        *,
        event: str,
        ok: bool,
        source: str,
        message: str | None = None,
        payload: Json | None = None,
    ) -> None:
        if self._manager is None:
            return
        body: Json = {
            "version": 1,
            "process_id": self._process_id,
            "event": str(event),
            "ok": bool(ok),
            "source": str(source),
            "message": str(message or ""),
        }
        if payload is not None:
            body["payload"] = payload
        try:
            self._manager.publish_event(
                topic="sequencer.lifecycle",
                payload=body,
                include_process_id=True,
                include_ts=True,
            )
        except Exception:
            pass

    def _try_publish_log_payload(self, payload: Json, *, timeout_ms: int = 120) -> bool:
        try:
            resp = self._require_manager().call(
                {"type": "manager.logs.publish", "payload": payload},
                timeout_ms=timeout_ms,
            )
        except Exception:
            return False
        return isinstance(resp, dict) and resp.get("ok") is True

    def _queue_log_payload(self, payload: Json) -> None:
        self._pending_log_payloads.append(payload)

    def _flush_pending_logs(self, *, max_items: int = 8) -> None:
        for _ in range(max(0, int(max_items))):
            if not self._pending_log_payloads:
                return
            payload = self._pending_log_payloads[0]
            if not self._try_publish_log_payload(payload, timeout_ms=80):
                return
            self._pending_log_payloads.popleft()

    @staticmethod
    def _emit_stderr_fallback(*, severity: str, message: str) -> None:
        try:
            sys.stderr.write(f"[sequencer][{severity}] {message}\n")
            sys.stderr.flush()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> None:
    ns = _parse_args(argv)
    sequencer = SequencerProcess(
        manager_rpc=ns.manager_rpc,
        manager_pub=ns.manager_pub,
        process_id=ns.process_id,
        rpc_timeout_ms=ns.rpc_timeout_ms,
        heartbeat_endpoint=ns.heartbeat_endpoint,
        heartbeat_period_s=ns.heartbeat_period_s,
    )
    sequencer.run()


if __name__ == "__main__":
    main()
