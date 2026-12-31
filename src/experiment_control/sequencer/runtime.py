from __future__ import annotations

import json
import math
import re
import statistics
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from ..contracts.context_fields import SEQUENCER_RUN_ID_FIELD
from ..driver import extract_value
from ..types import is_extractor_kind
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
    UseStep,
    TryStep,
    WhileStep,
    WaitUntilStep,
)
from .eval import (
    OperandError,
    TemplateError,
    eval_condition,
    render_templates,
    to_attrdict,
)
from .plan import (
    PlanStepRef,
    call_list_sources,
    iter_plan_steps,
    single_list_param,
)
from .plan import worse as plan_worse
from .progress import StepDurationStats
from .run_events import RunEventLog
from .ranges import generate_from_gen
from .source_info import StepSourceInfo, step_kind, step_summary
from .var_resolution import resolve_vars

# Floor applied to `wait_until.every_s` (and the poll-timeout floor itself) so
# a misconfigured sequence (e.g. `every_s: 0`) can't peg the process loop at
# ~1000Hz for the duration of the wait. The old fixed 50ms poll made this
# impossible; the dynamic poll timeout (F15) reintroduces the risk without
# this clamp.
_MIN_WAIT_EVERY_S = 0.005

# Bound on how long the outer loop may wait between checks while an adaptive
# `observe` trial is pending (e.g. waiting on an `analysis_output` metric).
# Real wakeups mostly come from the analysis SUB socket firing, but this caps
# the fallback poll so the runtime's own `timeout_s` bookkeeping for that
# source is also checked at a reasonable cadence instead of the full 50ms
# ceiling.
_ADAPTIVE_OBSERVE_POLL_S = 0.02

# Pending `parallel` and `set_context` steps finish on worker threads, which
# wake the outer loop's poll themselves (`PollWakeup` in sequencer.py). These
# rechecks are the fallback for a lost wake-up. On Windows the poll timeout is
# rounded up to the ~15.6ms system timer, so the real recheck is ~15ms there.
_PARALLEL_POLL_S = 0.005
_SET_CONTEXT_POLL_S = 0.005


@dataclass
class _Frame:
    steps: list[Step]
    index: int = 0
    on_exit: Callable[[], None] | None = None
    run_during_unwind: bool = False
    # Set on the frame a `use` step pushes: the caller's vars, restored by
    # on_exit. The progress walker needs them for the frames below this one.
    saved_vars: dict[str, Any] | None = None
    # The `use` step that pushed this frame, for status()["loops"] paths.
    use_step: Step | None = None


@dataclass
class _ForFrame:
    bind: dict[str, str]
    records: list[dict[str, Any]]
    index: int
    body: list[Step]
    # The loop step, for status()["loops"].
    step: Step | None = None


@dataclass
class _RepeatFrame:
    remaining: int
    body: list[Step]
    step: Step | None = None
    total: int = 0


@dataclass
class _TryFrame:
    finally_steps: list[Step]
    finalizing: bool = False


@dataclass
class _WhileFrame:
    condition: Any
    body: list[Step]
    step: Step | None = None
    passes: int = 0


@dataclass
class _AdaptiveFrame:
    step: AdaptiveStep
    study_id: str
    controller: Any
    rendered_controller: dict[str, Any]
    rendered_space: dict[str, Any]
    started_t: float
    proposal: dict[str, Any] | None = None
    trials_completed: int = 0
    best_score: float | None = None
    no_improve_trials: int = 0


@dataclass
class _AdaptiveObserveState:
    frame: _AdaptiveFrame
    proposal: dict[str, Any]
    trial: dict[str, Any]
    repeats: int
    metrics_spec: dict[str, Any]
    current_repeat: int = 0
    started_t: float = 0.0
    # Next time the outer loop should re-check this trial (analysis_output
    # polling / timeout bookkeeping); set on each pending step. `None` until
    # the first pending tick.
    next_check_t: float | None = None


@dataclass
class _WaitState:
    start_t: float
    timeout_s: float
    every_s: float
    next_sample_t: float
    stable_for_s: float
    condition: Any
    sample_spec: dict[str, Any]
    reduce_spec: dict[str, Any] | None
    samples: list[tuple[float, Any]]
    max_samples: int
    stable_since: float | None = None
    last_value: Any = None
    last_age_s: float | None = None
    telemetry_label: str | None = None
    telemetry_max_age_s: float | None = None
    last_call_error: str | None = None


# Call failures that retrying cannot fix: the target or action does not exist
# or the parameters are wrong. `retryable: false` on the error says the same.
_PERMANENT_CALL_ERROR_CODES = frozenset(
    {
        "unknown_command",
        "bad_parameters",
        "command_not_allowed",
        "invalid_params",
        "unknown_device",
        "unknown_process",
        "unknown_request",
    }
)


class _CallFailed(RuntimeError):
    """A sequencer value `call` that returned `ok: false`."""

    def __init__(self, message: str, error: Any) -> None:
        super().__init__(message)
        self.error = error

    @property
    def permanent(self) -> bool:
        error = self.error
        if not isinstance(error, dict):
            return False
        if error.get("retryable") is False:
            return True
        codes = {error.get("code")}
        details = error.get("details")
        if isinstance(details, dict):
            # Driver replies carry their own code under details (the
            # envelope code is the generic "device_error").
            codes.add(details.get("error_code"))
        return bool(codes & _PERMANENT_CALL_ERROR_CODES)


@dataclass(frozen=True)
class ParallelBranchOperation:
    source_index: int | None
    step: CallStep | SetStep


@dataclass(frozen=True)
class ParallelBranchPlan:
    index: int
    operations: tuple[ParallelBranchOperation, ...]
    env: dict[str, Any]
    path: str
    atomic: bool = False
    repeat_count: int | None = None


@dataclass(frozen=True)
class ParallelBranchResult:
    index: int
    ok: bool
    outputs: dict[str, Any]
    error: str | None = None
    path: str | None = None


def _collect_identifiers(value: Any, names: set[str]) -> None:
    if isinstance(value, str):
        names.update(_IDENTIFIER_RE.findall(value))
    elif isinstance(value, dict):
        for key, item in value.items():
            _collect_identifiers(key, names)
            _collect_identifiers(item, names)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_identifiers(item, names)


def _build_env_view(
    env: dict[str, Any], vars_map: dict[str, Any], *, walk_copy: bool = False
) -> dict[str, Any]:
    """Template environment: vars win over assigned and loop-bound names.

    Used for the live run (`self._env`) and for the progress walk's copies
    (`walk_copy=True`), whose private bookkeeping keys are dropped.
    """
    if walk_copy:
        out = {key: value for key, value in env.items() if key not in _WALK_PRIVATE_KEYS}
    else:
        out = dict(env)
    out.update(vars_map)
    out["vars"] = to_attrdict(vars_map)
    return out


def _mark_stale(env: dict[str, Any], names: set[str] | frozenset[str]) -> None:
    if names:
        env[_WALK_STALE_KEY] = env.get(_WALK_STALE_KEY, frozenset()) | frozenset(names)


def _unmark_stale(env: dict[str, Any], names: set[str] | frozenset[str]) -> None:
    stale = env.get(_WALK_STALE_KEY)
    if stale and names:
        env[_WALK_STALE_KEY] = stale - frozenset(names)


def _status_scalar(value: Any) -> Any:
    """A loop value as status can send it: JSON scalars, else None."""
    item = getattr(value, "item", None)
    if callable(item) and not isinstance(value, (list, dict, str)):
        try:
            value = item()
        except Exception:
            return None
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def _render_seconds(value: Any, env_view: dict[str, Any]) -> float | None:
    """A duration field rendered to seconds, or None if it can't be yet."""
    if value is None:
        return None
    try:
        seconds = float(render_templates(value, env_view))
    except Exception:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


_PlanPathIndex = dict[int, tuple[Step, list[str]]]


def _plan_path_index(refs: list[PlanStepRef]) -> _PlanPathIndex:
    """id(step) -> (step, every plan path it is listed under)."""
    index: _PlanPathIndex = {}
    for ref in refs:
        index.setdefault(id(ref.step), (ref.step, []))[1].append(ref.path)
    return index


def _plan_path_in(index: _PlanPathIndex, step: Step, use_path: str | None) -> str | None:
    """`step`'s plan path when it runs under the `use` step at `use_path`.

    `use_path` is None for the loaded sequence itself. A used sequence's
    steps are listed once per place it is used: pick the one under it.
    """
    cached = index.get(id(step))
    if cached is None or cached[0] is not step:
        return None
    head = "" if use_path is None else f"{use_path}.use.steps["
    for path in cached[1]:
        if path.startswith(head) and ".use.steps[" not in path[len(head) :]:
            return path
    return None


def _plan_uncounted_paths(
    refs: list[PlanStepRef], failed_path: str | None
) -> frozenset[str]:
    """Paths of the plan steps a walk that failed at `failed_path` didn't count.

    That is the failing step and everything after it in document order, plus
    the whole body of the outermost loop around it (its earlier steps were
    only counted for the passes walked before the failure).
    """
    start = next(
        (index for index, ref in enumerate(refs) if ref.path == failed_path), None
    )
    if failed_path is None or start is None:
        return frozenset(ref.path for ref in refs)
    loop_path: str | None = None
    for ref in refs[:start]:
        if isinstance(
            ref.step, (ForStep, RepeatStep, WhileStep, AdaptiveStep)
        ) and failed_path.startswith(ref.path + "."):
            loop_path = ref.path
            break
    out = {ref.path for ref in refs[start:]}
    if loop_path is not None:
        out.update(ref.path for ref in refs if ref.path.startswith(loop_path + "."))
    return frozenset(out)


def _with_scale_note(own: str | None, scale_note: str) -> str:
    """A loop's note with `scale_note` replacing any earlier scale note.

    Loops nested in several scaled loops would otherwise collect one note
    per level; the last (outermost) one explains the final count.
    """
    kept = [
        part
        for part in (own or "").split("; ")
        if part and not _SCALE_NOTE_RE.fullmatch(part)
    ]
    return "; ".join([*kept, scale_note])


def _type_label(value: Any) -> str:
    if value is None:
        return "None"
    return type(value).__name__


def _as_float(value: Any, what: str) -> float:
    """float(value) with a field-aware error instead of Python's raw one."""
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what}, got {value!r}") from None


def _as_int(value: Any, what: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what}, got {value!r}") from None


def _describe_condition(cond: Any, limit: int = 200) -> str:
    try:
        text = json.dumps(cond, default=str)
    except Exception:
        text = str(cond)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _extract_from_result(result: Any, spec: Any, *, label: str) -> Any:
    """`extract_value` with messages that name the label and the real problem."""
    kind = spec.get("kind", "scalar") if isinstance(spec, dict) else "scalar"
    ref = spec.get("ref") if isinstance(spec, dict) else None
    if kind == "scalar":
        return result
    if kind == "key":
        if not isinstance(result, dict):
            raise ValueError(
                f"{label}: call result is {_article(result)}, "
                f"not a mapping with key {ref!r}"
            )
        if ref not in result:
            keys = ", ".join(str(k) for k in result) or "(none)"
            raise ValueError(f"{label}: result has no key {ref!r} (keys: {keys})")
        return result[ref]
    if kind == "index":
        if not isinstance(result, (list, tuple, str)):
            raise ValueError(
                f"{label}: call result is {_article(result)}, "
                f"not a list with index {ref!r}"
            )
        try:
            return result[ref]  # type: ignore[index]
        except (IndexError, TypeError):
            raise ValueError(
                f"{label}: cannot take index {ref!r} of a result with "
                f"{len(result)} items"
            ) from None
    if kind == "attr":
        if not isinstance(ref, str) or not hasattr(result, ref):
            raise ValueError(
                f"{label}: call result ({_type_label(result)}) has no attribute {ref!r}"
            )
        return getattr(result, ref)
    if not is_extractor_kind(kind):
        raise ValueError(f"{label}: unknown extractor kind {kind!r}")
    return extract_value(result, kind=kind, ref=ref)


def _article(value: Any) -> str:
    name = _type_label(value)
    return f"a {name}" if name != "None" else "None"


def _serpentine_index(env: dict[str, Any]) -> int | None:
    raw = env.get("__loop_index")
    return int(raw) if raw is not None else None


def parallel_repeat_count(step: RepeatStep, env: dict[str, Any]) -> int:
    """Render and validate one restricted parallel repeat count."""
    try:
        times = int(render_templates(step.times, env))
    except (TypeError, ValueError) as exc:
        raise ValueError("parallel repeat.times must render to an integer") from exc
    if times <= 0:
        raise ValueError("parallel repeat.times must be greater than zero")
    return times


def parallel_branch_operations(
    step: Step, env: dict[str, Any] | None = None
) -> tuple[ParallelBranchOperation, ...]:
    """Return the body operations for one supported parallel branch."""
    if isinstance(step, (CallStep, SetStep)):
        return (ParallelBranchOperation(source_index=None, step=step),)
    if isinstance(step, (AtomicStep, RepeatStep)):
        if isinstance(step, RepeatStep):
            if env is None:
                raise ValueError("parallel repeat branches require a render environment")
            parallel_repeat_count(step, env)
        branch_kind = "repeat" if isinstance(step, RepeatStep) else "atomic"
        operations: list[ParallelBranchOperation] = []
        for source_index, child in enumerate(step.body):
            if getattr(child, "disabled", False):
                continue
            if not isinstance(child, (CallStep, SetStep)):
                raise ValueError(
                    f"parallel {branch_kind} branches currently support only "
                    "call and set steps"
                )
            operations.append(
                ParallelBranchOperation(source_index=source_index, step=child)
            )
        return tuple(operations)
    raise ValueError(
        "parallel branches currently support only call, set, atomic, and repeat steps"
    )


def parallel_step_output_names(step: CallStep | SetStep) -> set[str]:
    if not isinstance(step, CallStep):
        return set()
    names: set[str] = set()
    if step.save_as:
        names.add(str(step.save_as))
    if step.extract:
        names.add(str(step.save_as or "value"))
    if step.assign:
        names.update(str(name) for name in step.assign)
    return names


def _raise_for_failed_response(response: dict[str, Any]) -> None:
    """Raise with the response's error text when a branch request failed."""
    if response.get("ok", False):
        return
    error = response.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code") or error
    raise RuntimeError(str(error or "request failed"))


def run_parallel_branch(
    plan: ParallelBranchPlan,
    *,
    call_device: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    call_process: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None,
) -> ParallelBranchResult:
    """Execute one branch sequentially against a branch-local environment."""
    env = dict(plan.env)
    outputs: dict[str, Any] = {}
    repeat_count = plan.repeat_count or 1
    for repeat_index in range(repeat_count):
        for operation in plan.operations:
            step = operation.step
            if plan.repeat_count is not None:
                operation_path = (
                    f"{plan.path}.repeat.do[{operation.source_index}] "
                    f"(iteration {repeat_index + 1}/{plan.repeat_count})"
                )
            elif plan.atomic:
                operation_path = f"{plan.path}.atomic.do[{operation.source_index}]"
            else:
                operation_path = plan.path
            try:
                if isinstance(step, SetStep):
                    device = str(render_templates(step.device, env) or "").strip()
                    if not device:
                        raise ValueError("set.device rendered empty")
                    value = render_templates(step.value, env)
                    response = call_device(
                        device,
                        "set",
                        {"name": step.name, "value": value},
                    )
                    _raise_for_failed_response(response)
                else:
                    device = str(render_templates(step.device, env) or "").strip()
                    process = str(
                        render_templates(step.process or "", env) or ""
                    ).strip()
                    action = str(render_templates(step.action, env) or "").strip()
                    if device and process:
                        raise ValueError("call may set only one of device / process")
                    if (not device and not process) or not action:
                        raise ValueError("call target rendered empty device/process or action")
                    params = render_templates(step.params, env)
                    if process:
                        if call_process is None:
                            raise RuntimeError("process calls not supported")
                        response = call_process(process, action, params)
                    else:
                        response = call_device(device, action, params)

                    _raise_for_failed_response(response)
                    if step.extract and step.assign:
                        raise ValueError("extract and assign are mutually exclusive")
                    if step.save_as:
                        env[step.save_as] = response
                        outputs[step.save_as] = response
                    if step.extract:
                        value = extract_value(
                            response.get("result"),
                            kind=step.extract.get("kind", "scalar"),
                            ref=step.extract.get("ref"),
                        )
                        target = step.save_as or "value"
                        env[target] = value
                        outputs[target] = value
                    if step.assign:
                        result = response.get("result")
                        for key, spec in step.assign.items():
                            if not isinstance(spec, dict):
                                continue
                            value = extract_value(
                                result,
                                kind=spec.get("kind", "scalar"),
                                ref=spec.get("ref"),
                            )
                            env[key] = value
                            outputs[key] = value
            except Exception as exc:
                return ParallelBranchResult(
                    index=plan.index,
                    ok=False,
                    outputs={},
                    error=str(exc),
                    path=operation_path,
                )
    return ParallelBranchResult(index=plan.index, ok=True, outputs=outputs)


def _pause_info(reason: Any, source: Any, trigger: Any) -> dict[str, Any]:
    return {
        "reason": str(reason) if reason not in (None, "") else None,
        "source": str(source) if source not in (None, "") else None,
        "trigger": trigger if isinstance(trigger, dict) else None,
    }


class _EstimateUnknown(Exception):
    """Raised by the remaining-work walk when a step count cannot be known."""


# Private keys in the walker's env: the vars in effect for that part of the
# walk (a `use` step swaps them) and the "stale" names, whose value in the
# walk's env is not what the run will see when it gets there (assigned by a
# call or a wait_until, or by an earlier iteration of an enclosing loop).
_WALK_VARS_KEY = "__walk_vars__"
_WALK_STALE_KEY = "__walk_stale__"
_WALK_PRIVATE_KEYS = (_WALK_VARS_KEY, _WALK_STALE_KEY)
# Time budget for one walk: a loop whose body has to be walked record by
# record is scaled from the records walked so far once it is used up.
_WALK_BUDGET_S = 0.02
_LEAF_STEP_TYPES = (
    CallStep,
    SetStep,
    SleepStep,
    WaitUntilStep,
    PauseStep,
    ParallelStep,
    AssignStep,
    SetContextStep,
)
# Re-walk the stack at most this often (the walk runs inside status(), which
# blocks the process loop). Between walks, finished steps are subtracted from
# the cached counts.
_PROGRESS_REWALK_PERIOD_S = 1.0
# Time budget for sequencer.plan's walk: it runs on request rather than on
# every status poll, so it may look further before scaling long loops.
_PLAN_WALK_BUDGET_S = 0.25
# A `for` loop in status()["loops"] lists its values only up to this many
# records (status is polled every second or two).
_LOOP_VALUES_MAX = 256
_ESTIMATE_RECORDS_CACHE_MAX = 256
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The note _walk_records gives a loop it scaled from its first records.
_SCALE_NOTE_RE = re.compile(r"loop of \d+ items estimated from its first \d+")


@dataclass
class _RemainingWork:
    """How many more times each step object will execute."""

    counts: dict[int, int] = field(default_factory=dict)
    steps: dict[int, Step] = field(default_factory=dict)
    # Rendered seconds summed over the remaining executions of each sleep
    # step, and how many executions that sum covers (rendering can fail).
    sleep_seconds: dict[int, float] = field(default_factory=dict)
    sleep_rendered: dict[int, int] = field(default_factory=dict)
    approx_reason: str | None = None
    unwind: bool = False
    # Plan mode (`plan()`, for `sequencer.plan`): instead of giving up on a
    # count it can't know, the walk counts that part once and records per
    # step how sure its count is (see plan.CERTAINTIES) and why.
    plan: bool = False
    certainty: dict[int, str] = field(default_factory=dict)
    notes: dict[int, str] = field(default_factory=dict)
    # Loop step -> body passes (for records, repeat times, while/adaptive 1).
    iterations: dict[int, int] = field(default_factory=dict)
    # Counts of steps that may not run at all (the branch of an undecided
    # `if` the walk didn't pick, parallel branch operations): listed in the
    # plan but kept out of `counts`, so totals match the progress estimate.
    side_counts: dict[int, int] = field(default_factory=dict)
    # Loop step -> how sure its pass count is, when less than exact, and why.
    loop_certainty: dict[int, str] = field(default_factory=dict)
    loop_notes: dict[int, str] = field(default_factory=dict)
    # wait_until step -> its timeout rendered where the walk met it.
    wait_timeouts: dict[int, float | None] = field(default_factory=dict)
    # Set while walking a part whose counts are less than exact; applies to
    # every step added meanwhile.
    scope_certainty: str = "exact"
    scope_note: str | None = None
    unknown_reason: str | None = None

    def add(self, step: Step, n: int) -> None:
        key = id(step)
        self.counts[key] = self.counts.get(key, 0) + n
        self.steps[key] = step
        if self.plan:
            self.note_certainty(step, self.scope_certainty, self.scope_note)

    def note_certainty(self, step: Step, certainty: str, note: str | None) -> None:
        key = id(step)
        self.steps[key] = step
        current = self.certainty.get(key, "exact")
        merged = plan_worse(current, certainty)
        self.certainty[key] = merged
        if note and (key not in self.notes or merged != current):
            self.notes[key] = note

    def _scoped(self, certainty: str, note: str | None) -> tuple[str, str | None]:
        """The walk scope after narrowing it to at most `certainty` sure."""
        merged = plan_worse(self.scope_certainty, certainty)
        if merged != self.scope_certainty or self.scope_note is None:
            return merged, note
        return merged, self.scope_note

    @contextmanager
    def scope(self, certainty: str, note: str | None) -> Iterator[None]:
        """Walk part of the plan with counts at most `certainty` sure."""
        saved = (self.scope_certainty, self.scope_note)
        self.scope_certainty, self.scope_note = self._scoped(certainty, note)
        try:
            yield
        finally:
            self.scope_certainty, self.scope_note = saved

    def approximate(self, reason: str) -> None:
        if self.approx_reason is None:
            self.approx_reason = reason

    def child(
        self, certainty: str = "exact", note: str | None = None
    ) -> "_RemainingWork":
        """Empty work for a part walked apart, within this scope narrowed to
        at most `certainty` sure (see `scope`)."""
        scope_certainty, scope_note = self._scoped(certainty, note)
        return _RemainingWork(
            approx_reason=self.approx_reason,
            unwind=self.unwind,
            plan=self.plan,
            scope_certainty=scope_certainty,
            scope_note=scope_note,
        )

    def merge(self, other: "_RemainingWork") -> None:
        for key, n in other.counts.items():
            self.counts[key] = self.counts.get(key, 0) + n
        self.steps.update(other.steps)
        for key, value in other.sleep_seconds.items():
            self.sleep_seconds[key] = self.sleep_seconds.get(key, 0.0) + value
        for key, n in other.sleep_rendered.items():
            self.sleep_rendered[key] = self.sleep_rendered.get(key, 0) + n
        if other.approx_reason is not None:
            self.approximate(other.approx_reason)
        self._merge_plan(other)

    def merge_side(self, other: "_RemainingWork", *, totals_unknown: bool = True) -> None:
        """Merge `other` as steps that may not run (plan only, no totals).

        `totals_unknown` passes on `other`'s unknown_reason: right for the
        untaken branch of an `if` (the progress estimate can't count it
        either), not for parallel branches, which no total includes.
        """
        for key, n in other.counts.items():
            self.side_counts[key] = self.side_counts.get(key, 0) + n
        for key, n in other.side_counts.items():
            self.side_counts[key] = self.side_counts.get(key, 0) + n
        self.steps.update(other.steps)
        self._merge_plan(other, include_side=False, totals_unknown=totals_unknown)

    def _merge_plan(
        self,
        other: "_RemainingWork",
        *,
        include_side: bool = True,
        totals_unknown: bool = True,
    ) -> None:
        if not other.plan:
            return
        for key, certainty in other.certainty.items():
            self.note_certainty(other.steps[key], certainty, other.notes.get(key))
        for key, n in other.iterations.items():
            self.iterations[key] = self.iterations.get(key, 0) + n
        for key, certainty in other.loop_certainty.items():
            current = self.loop_certainty.get(key, "exact")
            merged = plan_worse(current, certainty)
            self.loop_certainty[key] = merged
            note = other.loop_notes.get(key)
            if note and (key not in self.loop_notes or merged != current):
                self.loop_notes[key] = note
        for key, timeout in other.wait_timeouts.items():
            self.wait_timeouts.setdefault(key, timeout)
        if include_side:
            for key, n in other.side_counts.items():
                self.side_counts[key] = self.side_counts.get(key, 0) + n
        if (
            totals_unknown
            and other.unknown_reason is not None
            and self.unknown_reason is None
        ):
            self.unknown_reason = other.unknown_reason

    @property
    def total(self) -> int:
        return sum(self.counts.values())


class _NoStepReady:
    pass


_NO_STEP_READY = _NoStepReady()
StepResult = Step | _NoStepReady | None

# F5 fix: tick() used to run the inner step loop to completion (until a
# sleep/wait/pause step, or sequence end), so a scan made entirely of cheap
# steps (set/call/assign/for/repeat all return False from _execute_step)
# could run for the whole scan inside one tick() call. sequencer.py's run()
# only drains the RPC ROUTER (pause/stop/status) *between* tick() calls, so
# such a scan left the process unresponsive to control for its full
# duration. Bound the inner loop by wall-clock time and step count so
# run() regularly gets a chance to service RPC. Neither budget is checked
# while inside an atomic block (`_atomic_depth > 0`): atomic blocks must
# remain uninterruptible by anything other than their own completion,
# exactly as they already are with respect to stop/pause in
# `_check_stop_pause`.
_TICK_BUDGET_S = 0.010
_TICK_MAX_STEPS = 200


class SequencerRuntime:
    def __init__(
        self,
        *,
        call_device: Callable[[str, str, dict[str, Any]], dict[str, Any]],
        get_telemetry: Callable[[str, str], dict[str, Any] | None],
        set_stream_context: Callable[[str, str, int, dict[str, Any]], None],
        resolve_use: Callable[[str], SequenceSpec] | None = None,
        call_process: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
        get_process_telemetry: Callable[[str, str], dict[str, Any] | None] | None = None,
        expect_streams: Callable[[list[tuple[str, str]], int], None] | None = None,
        begin_set_context: Callable[[list[tuple[str, str]], int, dict[str, Any]], Any]
        | None = None,
        poll_set_context: Callable[[Any, float], tuple[bool, str | None]] | None = None,
        begin_parallel: Callable[[list[ParallelBranchPlan]], Any] | None = None,
        poll_parallel: Callable[
            [Any], tuple[bool, list[ParallelBranchResult] | None]
        ]
        | None = None,
    ) -> None:
        self._call_device = call_device
        self._get_telemetry = get_telemetry
        self._set_stream_context = set_stream_context
        self._resolve_use = resolve_use
        # Process RPC + process telemetry sampling. Optional so existing
        # constructions (and tests) that only wire device callbacks keep working;
        # a sequence that targets `process:` without these wired fails clearly.
        self._call_process = call_process
        self._get_process_telemetry = get_process_telemetry
        self._expect_streams = expect_streams
        # Non-blocking set_context dispatch (F8). Optional: when not wired,
        # `_execute_set_context_step` falls back to the previous synchronous
        # (blocking) path via `set_stream_context`/`expect_streams` above, so
        # existing callers/tests that only wire those keep working unchanged.
        self._begin_set_context = begin_set_context
        self._poll_set_context = poll_set_context
        self._begin_parallel = begin_parallel
        self._poll_parallel = poll_parallel

        self._spec: SequenceSpec | None = None
        self._vars: dict[str, Any] = {}
        self._base_vars: dict[str, Any] = {}
        self._env: dict[str, Any] = {}
        self._stack: list[
            _Frame | _ForFrame | _RepeatFrame | _TryFrame | _WhileFrame | _AdaptiveFrame
        ] = []
        self._state = "IDLE"
        self._pause_requested = False
        self._stop_requested = False
        self._last_error: str | None = None
        self._pending_terminal_state: str | None = None
        self._pending_terminal_error: str | None = None
        self._cleanup_failed = False
        self._cleanup_errors: list[dict[str, Any]] = []
        self._run_events = RunEventLog()
        # Who paused and why, while PAUSED (and the pending request before).
        self._pause_info: dict[str, Any] | None = None
        self._pause_request_info: dict[str, Any] | None = None
        self._sleep_until: float | None = None
        self._wait_state: _WaitState | None = None
        self._set_context_state: Any = None
        self._adaptive_observe_state: _AdaptiveObserveState | None = None
        self._parallel_state: Any = None
        self._parallel_pending_failure: str | None = None
        self._atomic_depth = 0
        self._current_step: str | None = None
        self._current_step_detail: dict[str, Any] | None = None
        self._last_error_detail: dict[str, Any] | None = None
        self._step_source_info: dict[int, StepSourceInfo] = {}
        self._context_id = -1
        self._analysis_outputs: list[dict[str, Any]] = []
        self._completed_steps = 0
        self._eta_min_completed_steps = 5
        self._step_durations = StepDurationStats()
        self._active_step: Step | None = None
        self._active_step_started_elapsed_s: float | None = None
        self._active_sleep_s: float | None = None
        # Elapsed run time at the previous step's finish; each step's duration
        # is measured from here so gaps between steps are attributed too.
        self._last_step_finished_elapsed_s = 0.0
        # Cached remaining-work walk (see _remaining_work()).
        self._work: _RemainingWork | None = None
        self._work_unknown_reason: str | None = None
        self._work_completed_at = -1
        self._work_walked_mono: float | None = None
        self._work_dirty = True
        self._work_skip_active = False
        self._finished_since_walk: dict[int, int] = {}
        self._estimate_records_cache: dict[str, list[dict[str, Any]]] = {}
        # id(body) -> (body, names its step counts depend on); see
        # _count_names().
        self._count_names_cache: dict[int, tuple[list[Step], frozenset[str]]] = {}
        self._assigned_cache: dict[int, tuple[list[Step], dict[str, list[Any]]]] = {}
        self._walk_deadline = 0.0
        # Names set from a call's result -> those calls; only filled while
        # plan() walks (see _plan_infer_for_records).
        self._plan_call_sources: dict[str, list[Any]] = {}
        # Step plan()'s walk was at when it failed, and the `use` steps it was
        # inside (outermost first); set only in plan mode.
        self._plan_walk_at: Step | None = None
        self._plan_use_chain: list[Step] = []
        # Executions per step when the current run loop began (see
        # StepDurationStats.run_counts), so plan() reports one loop's runs.
        self._loop_start_runs: dict[int, int] = {}
        # id(step) -> (step, its sequencer.plan paths); see _plan_path.
        self._plan_path_cache: _PlanPathIndex | None = None
        self._last_time_percent: float | None = None
        self._cleanup_has_steps = False
        self._loop_started_completed = 0
        self._loop_started_elapsed_s = 0.0
        self._progress_finished = False
        self._cleanup_frozen: dict[str, Any] | None = None
        self._cleanup_started_completed = 0
        self._run_started_mono: float | None = None
        self._run_ended_mono: float | None = None
        self._paused_total_s = 0.0
        self._paused_started_mono: float | None = None
        self._adaptive_studies: dict[str, dict[str, Any]] = {}
        self._adaptive_start_modes: dict[str, str] = {}
        self._run_id = 0
        self._next_run_id = 1
        self._loop_mode = "once"
        self._loops_target: int | None = None
        self._loops_completed = 0
        self._vars_override_active: dict[str, Any] = {}
        self._use_stack: list[str] = []
        self._step_handlers: dict[type[Any], Callable[[Any], bool]] = {}
        self._register_step_handlers()

    def _clear_set_context_state(self) -> None:
        """Discard a pending/finished set_context dispatch.

        Used everywhere `_set_context_state` is reset -- normal completion,
        stop/pause, fail, terminal unwind, loop restart -- so an abandoned
        dispatch (e.g. the operator stopped the run mid-retry) gets a
        best-effort abort instead of silently running to completion in the
        background (F8#3). The dispatch object is opaque to this class (it
        may be the fallback path's `None`, or whatever `begin_set_context`
        returned); if it exposes a no-arg `cancel()`, call it, but don't
        assume it does.
        """
        state = self._set_context_state
        self._set_context_state = None
        if state is None:
            return
        cancel = getattr(state, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass

    def _clear_parallel_state(self) -> None:
        state = self._parallel_state
        self._parallel_state = None
        self._parallel_pending_failure = None
        if state is None:
            return
        cancel = getattr(state, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_loaded(self) -> bool:
        return self._spec is not None

    @property
    def base_vars(self) -> dict[str, Any]:
        """The loaded sequence's vars as written (before resolving and overrides)."""
        return dict(self._base_vars)

    def load(
        self,
        spec: SequenceSpec,
        *,
        step_source_info: dict[int, StepSourceInfo] | None = None,
    ) -> None:
        if self._state == "RUNNING":
            raise RuntimeError("Cannot load while running")
        self._spec = spec
        self._base_vars = dict(spec.vars)
        self._vars = resolve_vars(spec.vars)
        self._env = {}
        self._stack = []
        self._pause_requested = False
        self._stop_requested = False
        self._last_error = None
        self._last_error_detail = None
        self._pending_terminal_state = None
        self._pending_terminal_error = None
        self._cleanup_failed = False
        self._cleanup_errors = []
        self._sleep_until = None
        self._wait_state = None
        self._clear_set_context_state()
        self._adaptive_observe_state = None
        self._clear_parallel_state()
        self._atomic_depth = 0
        self._current_step = None
        self._current_step_detail = None
        self._step_source_info = dict(step_source_info or {})
        self._state = "IDLE"
        self._adaptive_start_modes = {}
        self._loop_mode = "once"
        self._loops_target = None
        self._loops_completed = 0
        self._vars_override_active = {}
        self._use_stack = []
        self._reset_progress()

    def start(
        self,
        adaptive: dict[str, Any] | None = None,
        *,
        repeat_count: int | None = None,
        continuous: bool = False,
        vars_override: dict[str, Any] | None = None,
    ) -> None:
        if self._spec is None:
            raise RuntimeError("No sequence loaded")
        if continuous:
            loop_mode = "continuous"
            loops_target = None
        else:
            if repeat_count is None:
                loops_target = 1
            else:
                try:
                    loops_target = int(repeat_count)
                except Exception as exc:
                    raise TypeError("sequencer.start repeat_count must be an integer") from exc
                if loops_target <= 0:
                    raise ValueError("sequencer.start repeat_count must be > 0")
            loop_mode = "repeat" if loops_target > 1 else "once"

        vars_override_map: dict[str, Any] = {}
        if vars_override is not None:
            if not isinstance(vars_override, dict):
                raise TypeError("sequencer.start vars_override must be a dict")
            for raw_key, raw_value in vars_override.items():
                key = str(raw_key).strip()
                if not key:
                    raise ValueError("sequencer.start vars_override keys must be non-empty")
                vars_override_map[key] = raw_value
        if self._spec.vars:
            unknown = sorted(key for key in vars_override_map if key not in self._spec.vars)
            if unknown:
                raise ValueError(
                    "sequencer.start vars_override contains unknown keys: "
                    + ", ".join(unknown)
                )
        elif vars_override_map:
            raise ValueError(
                "sequencer.start vars_override cannot be used when sequence.vars is empty"
            )

        merged_vars = dict(self._base_vars)
        merged_vars.update(vars_override_map)
        self._vars = resolve_vars(merged_vars)
        self._vars_override_active = dict(vars_override_map)

        self._run_id = self._next_run_id
        self._next_run_id += 1
        self._loop_mode = loop_mode
        self._loops_target = loops_target
        self._loops_completed = 0
        self._use_stack = []

        self._stack = [_Frame(self._spec.steps)]
        self._adaptive_start_modes = self._normalize_adaptive_start_modes(adaptive)
        self._pause_requested = False
        self._stop_requested = False
        self._last_error = None
        self._last_error_detail = None
        self._pending_terminal_state = None
        self._pending_terminal_error = None
        self._cleanup_failed = False
        self._cleanup_errors = []
        self._env = {}
        self._sleep_until = None
        self._wait_state = None
        self._clear_set_context_state()
        self._adaptive_observe_state = None
        self._clear_parallel_state()
        self._atomic_depth = 0
        self._current_step = None
        self._current_step_detail = None
        self._reset_progress()
        now = time.monotonic()
        self._run_started_mono = now
        self._run_ended_mono = None
        self._run_events.reset()
        self._pause_info = None
        self._pause_request_info = None
        self._state = "RUNNING"

    def request_pause(
        self,
        *,
        reason: str | None = None,
        source: str | None = None,
        trigger: Any = None,
    ) -> None:
        """Pause at the next interruptible point; `reason`/`source`/`trigger`
        (e.g. the watchdog rule that tripped) are kept and shown with it."""
        if self._pause_request_info is None or not self._pause_requested:
            self._pause_request_info = _pause_info(reason, source, trigger)
        self._pause_requested = True

    def resume(self, *, source: str | None = None) -> None:
        if self._state == "PAUSED":
            now = time.monotonic()
            paused_s = (
                max(0.0, now - self._paused_started_mono)
                if self._paused_started_mono is not None
                else None
            )
            self._mark_pause_ended(now)
            self._pause_requested = False
            self._state = "RUNNING"
            self._record_event(
                "info",
                "resume",
                "Resumed" + (f" after {paused_s:.0f} s" if paused_s is not None else ""),
                source=source,
            )
            self._pause_info = None
            self._pause_request_info = None

    def request_stop(self, *, reason: str | None = None, source: str | None = None) -> None:
        if self._state in {"RUNNING", "PAUSED"} and not self._stop_requested:
            self._record_event(
                "info",
                "stop",
                "Stop requested" + (f": {reason}" if reason else ""),
                source=source,
            )
        self._stop_requested = True
        if self._state == "PAUSED":
            # tick() only runs while _state == "RUNNING", so a stop requested
            # while paused would otherwise sit unprocessed forever (status
            # would keep reporting PAUSED). Un-pause so the next tick picks
            # up the stop request via the normal _check_stop_pause() path.
            self._mark_pause_ended(time.monotonic())
            self._pause_requested = False
            self._state = "RUNNING"

    def fail(self, reason: str) -> None:
        if self._state not in {"RUNNING", "PAUSED"}:
            return
        self._record_event("error", "external_fault", str(reason or "external fault"))
        now = time.monotonic()
        self._mark_pause_ended(now)
        self._pause_requested = False
        self._stop_requested = False
        if self._parallel_state is not None:
            self._parallel_pending_failure = str(reason or "external fault")
            return
        self._sleep_until = None
        self._wait_state = None
        self._clear_set_context_state()
        self._adaptive_observe_state = None
        self._clear_parallel_state()
        if self._begin_terminal_unwind("ERROR", str(reason or "external fault")):
            self._state = "RUNNING"
            return
        self._abandon_active_step(now)
        self._last_error = str(reason or "external fault")
        self._state = "ERROR"
        self._run_ended_mono = now

    def status(self) -> dict[str, Any]:
        effective_state = self._state
        if self._state == "RUNNING" and self._stop_requested:
            effective_state = "STOP_REQUESTED"
        return {
            "run_id": int(self._run_id),
            "state": effective_state,
            "current_step": self._current_step,
            "current_step_detail": self._current_step_detail,
            "loop_mode": self._loop_mode,
            "loops_completed": int(self._loops_completed),
            "loops_target": self._loops_target,
            "vars": dict(self._vars),
            "vars_override": dict(self._vars_override_active),
            "env": dict(self._env),
            "error": self._last_error,
            "error_detail": self._last_error_detail,
            "cleanup_active": self._pending_terminal_state is not None,
            "last_context_id": int(self._context_id),
            "next_context_id": int(self._context_id + 1),
            "progress": self._progress_snapshot(time.monotonic()),
            "pause": dict(self._pause_info)
            if self._state == "PAUSED" and self._pause_info
            else None,
            "run_events": self._run_events.summary(),
            "loops": self._active_loops(),
            "loaded_adaptive_ids": self._adaptive_step_ids(),
            "adaptive_studies": self._adaptive_studies_snapshot(),
        }

    def _active_loops(self) -> list[dict[str, Any]]:
        """Loops the run is inside, outermost first, for status()["loops"].

        `iteration` is the pass in progress (1-based; 0 before the first) and
        `count` the number of passes (None when only known at the end). A
        `for` loop also lists its records' bound values in run order, which
        for a shuffled loop is the order it visits them in (only when it has
        at most _LOOP_VALUES_MAX records).
        """
        if self._state not in {"RUNNING", "PAUSED"}:
            return []
        out: list[dict[str, Any]] = []
        # Plan path of the innermost `use` step the run is inside: loops in a
        # used sequence get the path sequencer.plan lists them under.
        use_path: str | None = None
        for frame in self._stack:
            if isinstance(frame, _Frame):
                if frame.use_step is not None:
                    use_path = self._plan_path(frame.use_step, use_path)
                continue
            if isinstance(frame, _ForFrame):
                entry = self._loop_entry(
                    frame.step, "for", frame.index, len(frame.records), use_path
                )
                entry["vars"] = list(frame.bind.values())
                entry["values"] = (
                    [
                        {
                            name: _status_scalar(record.get(source))
                            for source, name in frame.bind.items()
                        }
                        for record in frame.records
                    ]
                    if len(frame.records) <= _LOOP_VALUES_MAX
                    else None
                )
            elif isinstance(frame, _RepeatFrame):
                entry = self._loop_entry(
                    frame.step,
                    "repeat",
                    frame.total - frame.remaining,
                    frame.total,
                    use_path,
                )
            elif isinstance(frame, _WhileFrame):
                entry = self._loop_entry(frame.step, "while", frame.passes, None, use_path)
            elif isinstance(frame, _AdaptiveFrame):
                current = frame.trials_completed + (1 if frame.proposal is not None else 0)
                entry = self._loop_entry(frame.step, "adaptive", current, None, use_path)
            else:
                continue
            out.append(entry)
        return out

    def _loop_entry(
        self,
        step: Step | None,
        kind: str,
        iteration: int,
        count: int | None,
        use_path: str | None,
    ) -> dict[str, Any]:
        info = (
            self._step_source_info.get(id(step))
            if step is not None and use_path is None
            else None
        )
        path = info.path if info else None
        if step is not None and use_path is not None:
            path = self._plan_path(step, use_path)
        return {
            "kind": kind,
            "path": path,
            "line": info.line if info else None,
            "source": info.source if info else None,
            "summary": info.summary if info else (step_summary(step) if step else None),
            "iteration": int(iteration),
            "count": count,
        }

    def _plan_path(self, step: Step, use_path: str | None) -> str | None:
        """`step`'s path as sequencer.plan lists it (see `_plan_path_in`)."""
        if self._plan_path_cache is None:
            refs = (
                list(iter_plan_steps(self._spec.steps, "steps", self._resolve_use_spec))
                if self._spec is not None
                else []
            )
            self._plan_path_cache = _plan_path_index(refs)
        return _plan_path_in(self._plan_path_cache, step, use_path)

    @staticmethod
    def _plan_failed_path(
        refs: list[PlanStepRef], failed_at: Step | None, use_chain: list[Step]
    ) -> str | None:
        """Plan path of the step a failed walk stopped at, None if unknown."""
        if failed_at is None:
            return None
        index = _plan_path_index(refs)
        use_path: str | None = None
        for use_step in use_chain:
            use_path = _plan_path_in(index, use_step, use_path)
            if use_path is None:
                return None
        return _plan_path_in(index, failed_at, use_path)

    def plan(self, *, vars_override: dict[str, Any] | None = None) -> dict[str, Any]:
        """How often each step of the loaded sequence runs, start to finish.

        Uses the progress estimate's walk from the first step (see
        `_RemainingWork.plan`). Idle, it uses the loaded vars with
        `vars_override` applied (unknown names ignored, as in
        `sequencer.resolve_vars`); during a run it uses the run's vars, adds
        how often each step has run and its mean duration, and, once the
        remaining work can be counted exactly, gives exact counts
        (runs so far + runs to come) instead of the up-front plan. The plan
        covers one pass of the sequence, so with `repeat`/`continuous` loop
        modes "runs so far" are the current (or last) loop's.
        """
        spec = self._spec
        if spec is None:
            raise RuntimeError("No sequence loaded")
        live = self._state in {"RUNNING", "PAUSED"}
        if live:
            vars_map = self._top_level_vars()
            applied = dict(self._vars_override_active)
        else:
            overrides = {str(k).strip(): v for k, v in (vars_override or {}).items()}
            applied = {k: v for k, v in overrides.items() if k in self._base_vars}
            vars_map = resolve_vars({**self._base_vars, **applied})

        def resolve(name: str) -> SequenceSpec:
            return self._resolve_use_spec(name)

        work = _RemainingWork(plan=True)
        error: str | None = None
        saved_deadline = self._walk_deadline
        self._plan_call_sources = call_list_sources(spec.steps, resolve)
        # A run is waiting on this process loop: keep to the status budget.
        budget_s = _WALK_BUDGET_S * 2 if live else _PLAN_WALK_BUDGET_S
        self._walk_deadline = time.perf_counter() + budget_s
        self._plan_walk_at = None
        self._plan_use_chain = []
        try:
            self._walk_steps(spec.steps, {_WALK_VARS_KEY: vars_map}, work, 1)
        except _EstimateUnknown as exc:
            error = str(exc)
        except Exception as exc:
            error = f"plan failed: {exc}"
        finally:
            self._walk_deadline = saved_deadline
            self._plan_call_sources = {}
        failed_at, self._plan_walk_at = self._plan_walk_at, None
        use_chain, self._plan_use_chain = self._plan_use_chain, []

        now = time.monotonic()
        remaining = self._live_remaining_counts(now) if live else None
        env_view = _build_env_view({}, vars_map)
        refs = list(iter_plan_steps(spec.steps, "steps", resolve))
        uncounted: frozenset[str] = frozenset()
        if error is not None:
            uncounted = _plan_uncounted_paths(
                refs, self._plan_failed_path(refs, failed_at, use_chain)
            )
        entries = [
            self._plan_entry(
                ref,
                work,
                remaining,
                env_view,
                live=live,
                uncounted=f"not counted: {error}" if ref.path in uncounted else None,
            )
            for ref in refs
        ]
        # A sub-sequence used in two places is listed twice with the same
        # step objects: count each step once.
        unique: dict[int, tuple[Step, dict[str, Any]]] = {}
        for ref, entry in zip(refs, entries):
            unique.setdefault(id(ref.step), (ref.step, entry))
        totals = self._plan_totals(work, unique, remaining, error)
        return {
            "run_id": int(self._run_id),
            "state": self._state,
            "live": live,
            "vars_override": applied,
            "steps": entries,
            **totals,
        }

    def _plan_entry(
        self,
        ref: PlanStepRef,
        work: _RemainingWork,
        remaining: dict[int, int] | None,
        env_view: dict[str, Any],
        *,
        live: bool,
        uncounted: str | None,
    ) -> dict[str, Any]:
        step = ref.step
        key = id(step)
        kind = step_kind(step)
        info = self._step_source_info.get(key) if ref.use_id is None else None
        disabled = bool(getattr(step, "disabled", False))
        count = work.counts.get(key, 0) + work.side_counts.get(key, 0)
        certainty = work.certainty.get(key, "exact")
        note = work.notes.get(key)
        measured = self._step_durations.measured(step)
        runs_done = (
            max(0, measured[0] - self._loop_start_runs.get(key, 0)) if measured else 0
        )
        if remaining is not None:
            # The rest of the run can be counted exactly: so far + to come.
            count, certainty, note = runs_done + remaining.get(key, 0), "exact", None
        elif uncounted is not None and not disabled:
            # The walk stopped before it could count this step.
            certainty, note = "unknown", uncounted
            if live:
                count = max(count, runs_done)
        elif live and count < runs_done:
            # Idle, runs_done is the last run's, which may have had other vars.
            count = runs_done
        entry: dict[str, Any] = {
            "path": ref.path,
            "line": info.line if info else None,
            "source": info.source if info else None,
            "use_id": ref.use_id,
            "kind": kind,
            "summary": info.summary if info else step_summary(step),
            "disabled": disabled,
            "count": 0 if disabled else count,
            "certainty": certainty,
            "note": "disabled" if disabled else note,
            "runs_done": runs_done,
            "mean_s": measured[1] if measured else None,
        }
        if isinstance(step, (ForStep, RepeatStep, WhileStep, AdaptiveStep)):
            loop_certainty = work.loop_certainty.get(key, "exact")
            entry["iterations"] = (
                None if loop_certainty == "unknown" else work.iterations.get(key, 0)
            )
            entry["iterations_certainty"] = loop_certainty
            entry["iterations_note"] = work.loop_notes.get(key)
        if isinstance(step, SleepStep):
            rendered = work.sleep_rendered.get(key, 0)
            entry["seconds"] = (
                work.sleep_seconds[key] / rendered
                if rendered
                else _render_seconds(step.seconds, env_view)
            )
        if isinstance(step, WaitUntilStep):
            entry["timeout_s"] = (
                work.wait_timeouts[key]
                if key in work.wait_timeouts
                else _render_seconds(step.raw.get("timeout_s"), env_view)
            )
        return entry

    def _plan_totals(
        self,
        work: _RemainingWork,
        unique: dict[int, tuple[Step, dict[str, Any]]],
        remaining: dict[int, int] | None,
        error: str | None,
    ) -> dict[str, Any]:
        """Plan totals. `unique` maps id(step) -> (step, its plan entry)."""
        if remaining is not None:
            # Every count comes from the live stack: what the from-start walk
            # could not count no longer matters.
            runs_done = sum(int(entry["runs_done"]) for _, entry in unique.values())
            return {
                "total_runs": runs_done + sum(remaining.values()),
                "certainty": "exact",
                "unknown_reason": None,
                "approximate_reason": None,
                **self._plan_entry_times(unique),
            }
        unknown = error or work.unknown_reason
        certainty = "exact"
        for key in work.counts:
            certainty = plan_worse(certainty, work.certainty.get(key, "exact"))
        if unknown:
            certainty = "unknown"
        total: int | None = None if unknown else work.total
        wait_timeout_s: float | None = 0.0
        for key, n in work.counts.items():
            step = work.steps[key]
            if isinstance(step, WaitUntilStep) and wait_timeout_s is not None:
                timeout = work.wait_timeouts.get(key)
                wait_timeout_s = None if timeout is None else wait_timeout_s + n * timeout
        return {
            "total_runs": total,
            "certainty": certainty,
            "unknown_reason": unknown,
            "approximate_reason": work.approx_reason,
            "sleep_s": sum(work.sleep_seconds.values()),
            # Longest the main path's wait_untils can take (all at their
            # timeout); None when a timeout can't be rendered up front.
            "wait_timeout_s": wait_timeout_s,
            "estimated_s": (
                self._work_seconds(work) if self._step_durations.has_measurements else None
            ),
        }

    def _plan_entry_times(
        self, unique: dict[int, tuple[Step, dict[str, Any]]]
    ) -> dict[str, Any]:
        """sleep_s, wait_timeout_s and estimated_s from the entries' counts.

        For a live plan whose counts are exact, so its times follow the same
        counts (the from-start walk's may be partial or approximate). Times
        as in `_work_seconds`.
        """
        durations = self._step_durations
        sleep_s = 0.0
        wait_timeout_s: float | None = 0.0
        estimated_s = 0.0
        for step, entry in unique.values():
            n = int(entry["count"])
            if n <= 0:
                continue
            seconds = entry.get("seconds") if isinstance(step, SleepStep) else None
            if seconds is not None:
                sleep_s += n * seconds
                estimated_s += n * (seconds + durations.sleep_overhead_s)
                continue
            if isinstance(step, WaitUntilStep) and wait_timeout_s is not None:
                timeout = entry.get("timeout_s")
                wait_timeout_s = None if timeout is None else wait_timeout_s + n * timeout
            estimated_s += n * (durations.estimate(step, step_kind(step)) or 0.0)
        return {
            "sleep_s": sleep_s,
            "wait_timeout_s": wait_timeout_s,
            "estimated_s": estimated_s if durations.has_measurements else None,
        }

    def _top_level_vars(self) -> dict[str, Any]:
        """The run's own vars (a `use` step swaps `_vars` for its sequence's)."""
        for frame in self._stack:
            if isinstance(frame, _Frame) and frame.saved_vars is not None:
                return frame.saved_vars
        return self._vars

    def _live_remaining_counts(self, now: float) -> dict[int, int] | None:
        """Executions still to come per step, including the one in flight.

        None unless the remaining work can be counted exactly.
        """
        work = self._remaining_work(now)
        if work is None or work.approx_reason is not None:
            return None
        out: dict[int, int] = {}
        for key, count in work.counts.items():
            n = count - self._finished_since_walk.get(key, 0)
            if n > 0:
                out[key] = n
        active = self._active_step
        if active is not None and self._work_skip_active:
            # The cached walk ran while this step was in flight and so did
            # not count it.
            out[id(active)] = out.get(id(active), 0) + 1
        return out

    def adaptive_status(self) -> dict[str, Any]:
        return {
            "loaded_adaptive_ids": self._adaptive_step_ids(),
            "adaptive_studies": self._adaptive_studies_snapshot(),
        }

    def clear_adaptive_studies(self, study_id: str | None = None) -> int:
        if study_id is None:
            count = len(self._adaptive_studies)
            self._adaptive_studies.clear()
            return count
        if study_id in self._adaptive_studies:
            del self._adaptive_studies[study_id]
            return 1
        return 0

    def record_analysis_output(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            return
        self._analysis_outputs.append(dict(payload))
        if len(self._analysis_outputs) > 512:
            del self._analysis_outputs[0 : len(self._analysis_outputs) - 512]

    def next_poll_timeout_ms(self, ceiling_ms: int = 50, floor_ms: int = 1) -> int:
        """Time (in ms) until the next thing this runtime needs to act on.

        The outer process loop (`sequencer.py: run()`) blocks on an RPC/telemetry
        poll between ticks. If a `sleep` step or `wait_until` sample is due sooner
        than the fixed poll ceiling, using the ceiling as the poll timeout would
        quantize that deadline onto the poll cadence (F15). Report the earliest
        of any pending `_sleep_until` deadline, `_wait_state` deadline (next
        sample, `timeout_s`, or `stable_for_s`), `_adaptive_observe_state`
        recheck time, or the short recheck of a pending parallel or
        `set_context` step, clamped to `[floor_ms, ceiling_ms]`, so the caller can
        wake up exactly when needed instead of waiting out the full ceiling.

        When nothing is pending (none of the above),
        returns `ceiling_ms` unchanged so RPC responsiveness for
        pause/stop/status doesn't regress.

        `floor_ms` is clamped to at least 1ms here regardless of what the
        caller passes, so an already-elapsed deadline can never produce a
        zero/negative timeout (which would make the underlying poll
        non-blocking and busy-spin the loop).
        """
        floor_ms = max(1, int(floor_ms))
        if self._state != "RUNNING":
            return ceiling_ms
        deadlines = []
        if self._sleep_until is not None:
            deadlines.append(self._sleep_until)
        ws = self._wait_state
        if ws is not None:
            deadlines.append(ws.next_sample_t)
            if ws.timeout_s:
                deadlines.append(ws.start_t + ws.timeout_s)
            if ws.stable_for_s and ws.stable_since is not None:
                deadlines.append(ws.stable_since + ws.stable_for_s)
        aos = self._adaptive_observe_state
        if aos is not None and aos.next_check_t is not None:
            deadlines.append(aos.next_check_t)
        if self._parallel_state is not None:
            deadlines.append(time.monotonic() + _PARALLEL_POLL_S)
        if self._set_context_state is not None:
            deadlines.append(time.monotonic() + _SET_CONTEXT_POLL_S)
        if not deadlines:
            return ceiling_ms
        remaining_s = min(deadlines) - time.monotonic()
        remaining_ms = int(math.ceil(remaining_s * 1000.0))
        return max(floor_ms, min(ceiling_ms, remaining_ms))

    def tick(self) -> bool:
        """Advance the sequence by one tick, bounded by the per-tick budget.

        Returns True only when the tick returned *solely* because the step/time
        budget was exhausted while more step work is immediately runnable (no
        sleep/wait/pause/stop/error is blocking progress). This lets the caller
        (`sequencer.py`'s `run()`) distinguish "budget exhausted, resume ASAP"
        from "genuinely idle" (sleeping, waiting, paused, stopped, errored, or
        the sequence finished) and shorten its next RPC poll timeout accordingly
        instead of always waiting out the full poll ceiling — see F5/F15.
        """
        if self._state != "RUNNING":
            return False

        try:
            if self._pending_terminal_state is not None and not self._stack:
                self._finish_pending_terminal()
                return False

            if self._check_stop_pause():
                return False

            now = time.monotonic()
            if self._sleep_until is not None:
                if now < self._sleep_until:
                    return False
                self._sleep_until = None
                self._finish_active_step(now)

            if self._wait_state is not None:
                if not self._step_wait_until(now):
                    return False
                self._finish_active_step(time.monotonic())

            if self._set_context_state is not None:
                if not self._step_set_context(now):
                    return False
                self._finish_active_step(time.monotonic())

            if self._parallel_state is not None:
                if not self._step_parallel():
                    return False
                self._finish_active_step(time.monotonic())

            if self._adaptive_observe_state is not None:
                if not self._step_adaptive_observation(now):
                    return False

            tick_deadline = time.monotonic() + _TICK_BUDGET_S
            steps_executed = 0
            while self._state == "RUNNING":
                if self._check_stop_pause():
                    return False
                step = self._next_step()
                if isinstance(step, _NoStepReady):
                    return False
                if step is None:
                    if self._pending_terminal_state is not None:
                        self._finish_pending_terminal()
                        return False
                    if self._state == "RUNNING":
                        self._loops_completed += 1
                        if self._should_continue_run_loops():
                            self._prepare_next_run_loop()
                            continue
                        self._state = "STOPPED"
                        self._run_ended_mono = time.monotonic()
                        self._progress_finished = True
                    return False
                self._begin_active_step(step, time.monotonic())
                if self._execute_step(step):
                    if (
                        self._sleep_until is None
                        and self._wait_state is None
                        and self._set_context_state is None
                        and self._parallel_state is None
                    ):
                        self._finish_active_step(time.monotonic())
                    return False
                self._finish_active_step(time.monotonic())
                steps_executed += 1
                if self._interruptible() and (
                    steps_executed >= _TICK_MAX_STEPS
                    or time.monotonic() >= tick_deadline
                ):
                    # Budget exhausted, but the loop condition
                    # (`self._state == "RUNNING"`) still held and nothing
                    # blocking (sleep/wait/pause/stop) intervened: there is
                    # more step work ready right now.
                    return True
        except Exception as e:
            if not self._handle_runtime_exception(e):
                if self._last_error_detail is None:
                    self._last_error_detail = self._make_error_detail(str(e))
                self._abandon_active_step(time.monotonic())
                self._last_error = str(e)
                self._state = "ERROR"
                self._run_ended_mono = time.monotonic()
        return False

    def _env_view(self) -> dict[str, Any]:
        return _build_env_view(self._env, self._vars)

    def _record_index(self, record: dict[str, Any], fallback: int) -> int:
        raw = record.get("index", fallback)
        try:
            return int(raw)
        except Exception:
            return fallback

    def _bind_record(
        self, target: dict[str, Any], bind: dict[str, str], record: Any, index: int
    ) -> None:
        """Bind one `for` record into `target`: the live env or a walk copy."""
        if not isinstance(record, dict):
            raise TypeError("for loop items must resolve to records")
        for source, name in bind.items():
            if source not in record:
                raise KeyError(f"loop record is missing bound field {source!r}")
            target[name] = record[source]
        target["__loop_index"] = self._record_index(record, index)

    def _records_from_iterable(self, items: list[Any]) -> list[dict[str, Any]]:
        total = len(items)
        denom = max(1, total - 1)
        records: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            if isinstance(item, dict):
                record = dict(item)
                record.setdefault("index", index)
                record.setdefault("count", total)
                if "u" not in record:
                    record["u"] = (index / denom) if total > 1 else 0.0
            else:
                record = {
                    "value": item,
                    "index": index,
                    "u": (index / denom) if total > 1 else 0.0,
                    "count": total,
                }
            records.append(record)
        return records

    def _condition_holds(self, cond: Any, env_view: dict[str, Any], *, live: bool) -> bool:
        """Evaluate an if/while/wait_until condition; raises when it can't.

        `live=False` (the progress walk) never samples telemetry or makes
        calls: a condition that needs them raises instead.
        """
        return eval_condition(self._resolve_value(cond, env=env_view, live=live), env_view)

    def _eval_condition(self, cond: Any, kind: str, *, polling: bool = False) -> bool:
        """Evaluate a live `if`/`while`/`wait_until` condition.

        A condition that cannot be evaluated fails the step with a message
        naming the step kind. With `polling` (wait_until), failures caused by
        a missing value (a None sample compared with a number, a failed
        sample call) count as "not met yet"; template errors (unknown names,
        syntax errors, operators misused on real values) still fail the step.
        """
        try:
            return self._condition_holds(cond, self._env_view(), live=True)
        except Exception as exc:
            if polling and isinstance(exc, _CallFailed):
                if exc.permanent:
                    raise ValueError(
                        f"{kind} condition could not be evaluated: {exc}"
                    ) from exc
                if self._wait_state is not None:
                    self._wait_state.last_call_error = str(exc)
                return False
            if polling:
                if isinstance(exc, OperandError):
                    if exc.none_involved:
                        return False
                elif not isinstance(exc, TemplateError):
                    return False
            raise ValueError(
                f"{kind} condition could not be evaluated: {exc}"
            ) from exc

    def _interruptible(self) -> bool:
        """Whether the run loop may act on stop/pause/tick-budget right now.

        `False` while inside an `atomic` block (`_atomic_depth > 0`): atomic
        blocks must remain uninterruptible by anything other than their own
        completion. Single source of truth for the guard shared by
        `_check_stop_pause` and the per-tick step/time budget in `tick()`.
        """
        return self._atomic_depth == 0 and self._parallel_state is None

    def _check_stop_pause(self) -> bool:
        if self._stop_requested and self._interruptible():
            now = time.monotonic()
            self._mark_pause_ended(now)
            self._stop_requested = False
            if not self._begin_terminal_unwind("STOPPED", None):
                # No on_exit/finally work to unwind, so we go straight to
                # STOPPED without routing through `_begin_terminal_unwind`'s
                # own `_clear_set_context_state()` call. A set_context
                # dispatch can still be pending here (e.g. `stop` requested
                # while a stream's retry is in flight) and must still get
                # its best-effort cancel (F8#3) instead of being silently
                # abandoned/orphaned in `_set_context_state`.
                self._clear_set_context_state()
                self._abandon_active_step(now)
                self._state = "STOPPED"
                self._run_ended_mono = now
            return True
        if self._pause_requested and self._interruptible():
            self._mark_pause_started(time.monotonic())
            self._state = "PAUSED"
            self._enter_pause(self._pause_request_info or _pause_info(None, None, None))
            return True
        return False

    def _handle_runtime_exception(self, exc: Exception) -> bool:
        message = str(exc)
        if self._pending_terminal_state is not None:
            self._note_cleanup_failure(message)
            return True
        detail = self._make_error_detail(message)
        self._last_error_detail = detail
        self._record_event("error", "step_failed", message, step=detail.get("step"))
        return self._begin_terminal_unwind("ERROR", message)

    def _note_cleanup_failure(self, message: str) -> None:
        self._cleanup_failed = True
        detail = self._make_error_detail(str(message))
        self._cleanup_errors.append(detail)
        self._record_event("error", "cleanup_failed", str(message), step=detail.get("step"))
        cleanup_message = f"cleanup failed: {message}"
        if self._last_error_detail is not None:
            self._last_error_detail["cleanup_errors"] = list(self._cleanup_errors)
        if self._pending_terminal_error:
            if cleanup_message not in self._pending_terminal_error:
                self._pending_terminal_error = (
                    f"{self._pending_terminal_error}; {cleanup_message}"
                )
        else:
            self._pending_terminal_error = cleanup_message

    def _begin_terminal_unwind(self, state: str, error: str | None) -> bool:
        if self._pending_terminal_state is not None:
            return bool(self._stack)
        if not self._has_terminal_unwind_work():
            return False
        now = time.monotonic()
        self._cleanup_frozen = self._progress_core(now)
        self._cleanup_has_steps = self._has_finally_work()
        self._abandon_active_step(now)
        self._cleanup_started_completed = self._completed_steps
        self._work_dirty = True
        self._pending_terminal_state = state
        self._pending_terminal_error = error
        self._cleanup_failed = False
        self._cleanup_errors = []
        self._sleep_until = None
        self._wait_state = None
        self._clear_set_context_state()
        self._adaptive_observe_state = None
        self._clear_parallel_state()
        self._current_step = None
        self._current_step_detail = None
        return True

    def _has_finally_work(self) -> bool:
        """Whether a terminal unwind will run any `finally` steps.

        Other unwind work (atomic/use on_exit callbacks) runs no steps, so a
        stop with only that is not shown as a cleanup phase.
        """
        for frame in self._stack:
            if isinstance(frame, _TryFrame) and not frame.finalizing and frame.finally_steps:
                return True
            if isinstance(frame, _Frame) and frame.run_during_unwind:
                return True
        return False

    def _has_terminal_unwind_work(self) -> bool:
        for frame in reversed(self._stack):
            if isinstance(frame, _Frame) and frame.on_exit is not None:
                return True
            # A `finally` body already running (a step in it failed): the rest
            # of the cleanup still runs.
            if isinstance(frame, _Frame) and frame.run_during_unwind:
                return True
            if isinstance(frame, _TryFrame) and not frame.finalizing and frame.finally_steps:
                return True
        return False

    def _finish_pending_terminal(self) -> None:
        state = self._pending_terminal_state
        error = self._pending_terminal_error
        cleanup_failed = self._cleanup_failed
        self._pending_terminal_state = None
        self._pending_terminal_error = None
        self._cleanup_failed = False
        self._sleep_until = None
        self._wait_state = None
        self._clear_set_context_state()
        self._adaptive_observe_state = None
        self._clear_parallel_state()
        self._state = "ERROR" if cleanup_failed else str(state or "STOPPED")
        self._last_error = error if self._state == "ERROR" else None
        if self._state != "ERROR":
            self._last_error_detail = None
        self._run_ended_mono = time.monotonic()

    def _should_continue_run_loops(self) -> bool:
        if self._state != "RUNNING":
            return False
        if self._loop_mode == "continuous":
            return True
        if isinstance(self._loops_target, int):
            return self._loops_completed < self._loops_target
        return False

    def _prepare_next_run_loop(self) -> None:
        if self._spec is None:
            self._state = "STOPPED"
            self._run_ended_mono = time.monotonic()
            return
        self._stack = [_Frame(self._spec.steps)]
        self._env = {}
        self._sleep_until = None
        self._wait_state = None
        self._clear_set_context_state()
        self._adaptive_observe_state = None
        self._clear_parallel_state()
        self._pending_terminal_state = None
        self._pending_terminal_error = None
        self._cleanup_failed = False
        self._cleanup_errors = []
        self._atomic_depth = 0
        self._current_step = None
        self._current_step_detail = None
        self._use_stack = []
        self._loop_started_completed = self._completed_steps
        self._loop_started_elapsed_s = self._elapsed_run_s(time.monotonic())
        self._loop_start_runs = self._step_durations.run_counts()
        self._work_dirty = True

    def run_events(self) -> dict[str, Any]:
        """All events of the current (or last) run."""
        return {"run_id": int(self._run_id), **self._run_events.snapshot()}

    def note_external_log(self, *, severity: str, message: str, source: str | None) -> None:
        """A warning another process logged while this run was going. Tied to
        the step running at the time, which may not be what caused it."""
        if self._state not in {"RUNNING", "PAUSED"}:
            return
        self._record_event(severity, "log", message, source=source)

    def _record_event(
        self,
        severity: str,
        kind: str,
        message: str,
        *,
        step: Any = None,
        source: str | None = None,
        trigger: Any = None,
    ) -> None:
        self._run_events.record(
            severity=severity,
            kind=kind,
            message=message,
            elapsed_s=self._elapsed_run_s(time.monotonic()),
            step=step if step is not None else self._current_step_detail,
            source=source,
            trigger=trigger,
        )

    def _enter_pause(self, info: dict[str, Any]) -> None:
        self._pause_info = {**info, "elapsed_s": self._elapsed_run_s(time.monotonic())}
        self._pause_request_info = None
        source = info.get("source") or "unknown"
        reason = info.get("reason")
        # Automatic pauses (a watchdog rule tripped) are warnings; anyone
        # else pausing on purpose (operator, sequence, script) is info.
        automatic = source == "watchdog" or info.get("trigger") is not None
        self._record_event(
            "warning" if automatic else "info",
            "pause",
            f"Paused by {source}" + (f": {reason}" if reason else ""),
            source=source,
            trigger=info.get("trigger"),
        )

    def _reset_progress(self) -> None:
        self._completed_steps = 0
        self._step_durations.clear()
        self._loop_start_runs = {}
        self._plan_path_cache = None
        self._active_step = None
        self._active_step_started_elapsed_s = None
        self._active_sleep_s = None
        self._last_step_finished_elapsed_s = 0.0
        self._work = None
        self._work_unknown_reason = None
        self._work_completed_at = -1
        self._work_walked_mono = None
        self._work_dirty = True
        self._work_skip_active = False
        self._finished_since_walk = {}
        self._estimate_records_cache = {}
        self._count_names_cache = {}
        self._assigned_cache = {}
        self._last_time_percent = None
        self._cleanup_has_steps = False
        self._loop_started_completed = 0
        self._loop_started_elapsed_s = 0.0
        self._progress_finished = False
        self._cleanup_frozen = None
        self._cleanup_started_completed = 0
        self._run_started_mono = None
        self._run_ended_mono = None
        self._paused_total_s = 0.0
        self._paused_started_mono = None

    def _mark_pause_started(self, now: float) -> None:
        if self._paused_started_mono is None:
            self._paused_started_mono = now

    def _mark_pause_ended(self, now: float) -> None:
        if self._paused_started_mono is None:
            return
        self._paused_total_s += max(0.0, now - self._paused_started_mono)
        self._paused_started_mono = None

    def _elapsed_run_s(self, now: float) -> float:
        if self._run_started_mono is None:
            return 0.0
        effective_now = self._run_ended_mono if self._run_ended_mono is not None else now
        paused = self._paused_total_s
        if self._paused_started_mono is not None:
            paused += max(0.0, effective_now - self._paused_started_mono)
        return max(0.0, effective_now - self._run_started_mono - paused)

    def _begin_active_step(self, step: Step, now: float) -> None:
        if self._active_step is not None:
            self._abandon_active_step(now)
        self._active_step = step
        self._active_step_started_elapsed_s = self._elapsed_run_s(now)

    def _finish_active_step(self, now: float) -> None:
        step = self._active_step
        if step is None:
            return
        end_elapsed = self._elapsed_run_s(now)
        duration_s = max(0.0, end_elapsed - self._last_step_finished_elapsed_s)
        self._last_step_finished_elapsed_s = end_elapsed
        self._active_step = None
        self._active_step_started_elapsed_s = None
        self._completed_steps += 1
        self._step_durations.record(step, step_kind(step), duration_s)
        if isinstance(step, SleepStep) and self._active_sleep_s is not None:
            self._step_durations.record_sleep_overhead(duration_s - self._active_sleep_s)
        self._active_sleep_s = None
        if self._work_skip_active:
            # The cached walk ran while this step was in flight, so it never
            # counted this execution among the remaining work.
            self._work_skip_active = False
        else:
            key = id(step)
            self._finished_since_walk[key] = self._finished_since_walk.get(key, 0) + 1

    def _abandon_active_step(self, now: float) -> None:
        """Drop an interrupted step (stop/error) without recording its time.

        Otherwise the first cleanup step would inherit the interrupted step's
        start time, corrupting both its duration statistics and the count.
        """
        if self._active_step is None:
            return
        self._active_step = None
        self._active_step_started_elapsed_s = None
        self._active_sleep_s = None
        self._work_skip_active = False
        self._last_step_finished_elapsed_s = self._elapsed_run_s(now)

    def _progress_snapshot(self, now: float) -> dict[str, Any]:
        elapsed_s = self._elapsed_run_s(now)
        if self._cleanup_frozen is None:
            core = self._progress_core(now)
            phase = "run"
            cleanup_completed: int | None = None
            cleanup_total: int | None = None
        else:
            # Stop/error unwind: run progress stays where it was interrupted;
            # the ETA and cleanup counts describe the remaining cleanup.
            core = dict(self._cleanup_frozen)
            phase = "run"
            cleanup_completed = None
            cleanup_total = None
            core["eta_s"] = None
            if not self._cleanup_has_steps:
                pass
            elif self._pending_terminal_state is None:
                phase = "cleanup"
                cleanup_completed = self._completed_steps - self._cleanup_started_completed
                cleanup_total = cleanup_completed
                core["eta_s"] = 0.0
            else:
                phase = "cleanup"
                cleanup_completed = self._completed_steps - self._cleanup_started_completed
                work = self._remaining_work(now)
                if work is not None:
                    remaining_steps, remaining_s = self._remaining_totals(work, now)
                    cleanup_total = cleanup_completed + remaining_steps
                    core["eta_s"] = remaining_s
        eta_s = core.get("eta_s")
        eta_wall_ts: float | None = None
        if self._state == "RUNNING" and eta_s is not None:
            eta_wall_ts = time.time() + float(eta_s)
        current_step_elapsed_s: float | None = None
        if self._active_step_started_elapsed_s is not None:
            current_step_elapsed_s = max(
                0.0, elapsed_s - self._active_step_started_elapsed_s
            )
        return {
            "run_id": int(self._run_id),
            "elapsed_s": elapsed_s,
            **core,
            "eta_wall_ts": eta_wall_ts,
            "phase": phase,
            "cleanup_completed_steps": cleanup_completed,
            "cleanup_total_steps": cleanup_total,
            "current_step_elapsed_s": current_step_elapsed_s,
            "loop_mode": self._loop_mode,
            "loops_completed": int(self._loops_completed),
            "loops_target": self._loops_target,
        }

    def _progress_core(self, now: float) -> dict[str, Any]:
        """Step counts, percentages and ETA for the run (or current loop)."""
        elapsed_s = self._elapsed_run_s(now)
        completed = max(0, int(self._completed_steps))
        continuous = self._loop_mode == "continuous"
        loop_completed = max(0, completed - self._loop_started_completed)
        loop_elapsed_s = max(0.0, elapsed_s - self._loop_started_elapsed_s)
        live = self._state in {"RUNNING", "PAUSED"}

        remaining_steps: int | None
        remaining_s: float | None
        reason: str | None
        approximate = False
        if self._progress_finished:
            remaining_steps, remaining_s, reason = 0, 0.0, None
        else:
            work = self._remaining_work(now)
            if work is None:
                remaining_steps, remaining_s = None, None
                reason = self._work_unknown_reason
            else:
                remaining_steps, remaining_s = self._remaining_totals(work, now)
                reason = work.approx_reason
                approximate = reason is not None

        completed_out = loop_completed if continuous else completed
        total: int | None = None
        eta_s: float | None = None
        scope_elapsed_s = loop_elapsed_s if continuous else elapsed_s
        if remaining_steps is not None:
            loop_total = loop_completed + remaining_steps
            future_loops = 0
            if (
                not continuous
                and not self._progress_finished
                and isinstance(self._loops_target, int)
            ):
                # Later loops are assumed to look like the current one.
                future_loops = max(0, self._loops_target - self._loops_completed - 1)
            if continuous:
                total = loop_total
            else:
                total = completed + remaining_steps + future_loops * loop_total
            if remaining_s is not None:
                eta_s = remaining_s + future_loops * (loop_elapsed_s + remaining_s)
        if not self._progress_finished and (
            not live or completed < self._eta_min_completed_steps
        ):
            eta_s = None

        percent: float | None = None
        if total is not None and total > 0:
            completed_out = min(completed_out, total)
            percent = (completed_out / total) * 100.0
        time_percent: float | None = None
        if self._progress_finished:
            time_percent = 100.0
        elif eta_s is not None and (scope_elapsed_s + eta_s) > 0:
            time_percent = (scope_elapsed_s / (scope_elapsed_s + eta_s)) * 100.0
        if live:
            self._last_time_percent = time_percent
        elif time_percent is None:
            # Stopped or errored: keep the bar where it was rather than
            # switching to the (unrelated) step-based percent.
            time_percent = self._last_time_percent
        return {
            "completed_steps": completed_out,
            "total_steps": total,
            "total_steps_known": total is not None,
            "estimate_reason": reason,
            "approximate": approximate,
            "percent": percent,
            "time_percent": time_percent,
            "eta_s": eta_s,
            "scope": "loop" if continuous else "run",
        }

    def _remaining_totals(
        self, work: _RemainingWork, now: float
    ) -> tuple[int, float | None]:
        """Remaining step count (including the in-flight step) and seconds.

        Seconds is None until at least one step has been measured or some
        remaining step has no estimate at all.
        """
        steps = 0
        seconds = 0.0
        known = True
        durations = self._step_durations
        active = self._active_step
        # A walk taken before the in-flight step began still counts it; it is
        # added separately below with only its unfinished share of time.
        active_key = (
            id(active) if active is not None and not self._work_skip_active else None
        )
        for key, count in work.counts.items():
            n = count - self._finished_since_walk.get(key, 0)
            if key == active_key:
                n -= 1
            if n <= 0:
                continue
            steps += n
            step = work.steps[key]
            rendered_n = min(n, work.sleep_rendered.get(key, 0))
            if rendered_n:
                # A sleep's length is known before it runs: use the rendered
                # seconds (scaled to the executions still ahead) plus the
                # measured per-sleep overhead.
                per_sleep_s = work.sleep_seconds[key] / work.sleep_rendered[key]
                seconds += rendered_n * (per_sleep_s + durations.sleep_overhead_s)
                n -= rendered_n
                if n <= 0:
                    continue
            est = durations.estimate(step, step_kind(step))
            if est is None:
                known = False
            else:
                seconds += n * est
        if active is not None:
            steps += 1
            if isinstance(active, SleepStep) and self._sleep_until is not None:
                seconds += max(0.0, self._sleep_until - now)
            else:
                est = durations.estimate(active, step_kind(active))
                if est is None:
                    known = False
                else:
                    in_flight_s = (
                        self._elapsed_run_s(now) - self._last_step_finished_elapsed_s
                    )
                    seconds += max(0.0, est - in_flight_s)
        return steps, (seconds if known else None)

    def _remaining_work(self, now: float) -> _RemainingWork | None:
        """Cached walk of the work still ahead; None when it can't be counted.

        Re-walks only while the run is live, when something invalidated the
        cache (start, new loop, terminal unwind), or at most once per
        `_PROGRESS_REWALK_PERIOD_S` after steps have finished. In between,
        `_finished_since_walk` is subtracted from the cached counts.
        """
        if self._state in {"RUNNING", "PAUSED"} and self._work_needs_walk(now):
            try:
                work: _RemainingWork | None = self._walk_remaining()
                reason = None
            except _EstimateUnknown as exc:
                work, reason = None, str(exc)
            except Exception as exc:
                work, reason = None, f"step estimate failed: {exc}"
            self._work = work
            self._work_unknown_reason = reason
            self._work_completed_at = self._completed_steps
            self._work_walked_mono = now
            self._work_dirty = False
            self._work_skip_active = self._active_step is not None
            self._finished_since_walk = {}
        return self._work

    def _work_needs_walk(self, now: float) -> bool:
        if self._work_dirty:
            return True
        if self._completed_steps == self._work_completed_at:
            return False
        return (
            self._work_walked_mono is None
            or (now - self._work_walked_mono) >= _PROGRESS_REWALK_PERIOD_S
        )

    def _walk_remaining(self) -> _RemainingWork:
        """Count the step executions still ahead, from the live stack down."""
        work = _RemainingWork(unwind=self._pending_terminal_state is not None)
        self._walk_deadline = time.perf_counter() + _WALK_BUDGET_S
        base_env = dict(self._env)
        vars_map = self._vars
        for frame in reversed(self._stack):
            env = dict(base_env)
            env[_WALK_VARS_KEY] = vars_map
            if isinstance(frame, _Frame):
                # During unwind, frames not marked run_during_unwind are
                # discarded without running their remaining steps.
                if frame.run_during_unwind or not work.unwind:
                    self._walk_steps(frame.steps[frame.index :], env, work, 1)
                if frame.saved_vars is not None:
                    vars_map = frame.saved_vars
            elif work.unwind:
                if isinstance(frame, _TryFrame) and not frame.finalizing:
                    self._walk_steps(frame.finally_steps, env, work, 1)
            elif isinstance(frame, _ForFrame):
                self._walk_records(
                    frame.bind, frame.records, frame.index, frame.body, env, work, 1
                )
            elif isinstance(frame, _RepeatFrame):
                if frame.remaining > 0:
                    body_env = self._iteration_env(env, frame.body)
                    self._walk_steps(frame.body, body_env, work, frame.remaining)
            elif isinstance(frame, _TryFrame):
                if not frame.finalizing:
                    self._walk_steps(frame.finally_steps, env, work, 1)
            elif isinstance(frame, _WhileFrame):
                work.approximate(
                    "while loop assumed to finish after its current iteration"
                )
            elif isinstance(frame, _AdaptiveFrame):
                raise _EstimateUnknown("adaptive step has unknown trial count")
        return work

    def _walk_steps(
        self, steps: list[Step], env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        # `env` is updated in place as assigns are replayed, like the run's
        # single env; callers pass a copy where a scope must not leak.
        if mult <= 0:
            return
        for step in steps:
            self._walk_step(step, env, work, mult)

    def _walk_step(
        self, step: Step, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        if getattr(step, "disabled", False):
            return
        if work.plan:
            self._plan_walk_at = step
        work.add(step, mult)
        if work.unwind:
            # During terminal unwind only `finally` bodies run; every other
            # container is pushed and immediately discarded.
            if isinstance(step, TryStep):
                self._walk_steps(step.finally_steps, env, work, mult)
            return
        if isinstance(step, AssignStep):
            self._replay_assign(step, env)
            return
        if isinstance(step, SleepStep):
            self._note_sleep_seconds(step, env, work, mult)
            return
        if isinstance(step, _LEAF_STEP_TYPES):
            if isinstance(step, ParallelStep) and work.plan:
                self._plan_parallel_branches(step, env, work, mult)
            if isinstance(step, WaitUntilStep) and work.plan:
                work.wait_timeouts.setdefault(
                    id(step),
                    _render_seconds(step.raw.get("timeout_s"), self._estimate_env_view(env)),
                )
            # Values from calls, wait_until samples and parallel branches
            # can't be known ahead of time.
            outputs = self._assigned_names([step])
            if outputs:
                _mark_stale(env, outputs)
            return
        if isinstance(step, AtomicStep):
            self._walk_steps(step.body, env, work, mult)
            return
        if isinstance(step, TryStep):
            self._walk_steps(step.body, env, work, mult)
            self._walk_steps(step.finally_steps, env, work, mult)
            return
        if isinstance(step, UseStep):
            self._walk_use(step, env, work, mult)
            return
        if isinstance(step, RepeatStep):
            self._walk_repeat(step, env, work, mult)
            return
        if isinstance(step, ForStep):
            self._walk_for(step, env, work, mult)
            return
        if isinstance(step, IfStep):
            self._walk_if(step, env, work, mult)
            return
        if isinstance(step, WhileStep):
            self._walk_while(step, env, work, mult)
            return
        if isinstance(step, AdaptiveStep):
            if work.plan:
                self._plan_unknown_loop(
                    step,
                    step.body,
                    env,
                    work,
                    mult,
                    f"adaptive {step.id}: the number of trials is decided while running",
                )
                return
            raise _EstimateUnknown("adaptive step has unknown trial count")
        raise _EstimateUnknown(f"{step_kind(step)} step could not be estimated")

    def _walk_use(
        self, step: UseStep, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        try:
            spec = self._resolve_use_spec(step.sequence_id)
            merged = self._merged_use_vars(
                spec,
                step.args,
                env=self._estimate_env_view(env),
                base_vars=env.get(_WALK_VARS_KEY, self._vars),
            )
        except Exception as exc:
            if not work.plan:
                raise
            work.note_certainty(step, "unknown", f"use {step.sequence_id}: {exc}")
            work.unknown_reason = work.unknown_reason or f"use {step.sequence_id}: {exc}"
            return
        nested_env = dict(env)
        nested_env[_WALK_VARS_KEY] = merged
        if work.plan:
            # Left in place if the walk fails, to locate the failure.
            self._plan_use_chain.append(step)
        self._walk_steps(spec.steps, nested_env, work, mult)
        _mark_stale(env, self._assigned_names(spec.steps))
        if work.plan:
            self._plan_use_chain.pop()

    def _walk_repeat(
        self, step: RepeatStep, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        stale = self._flag_if_stale(step.times, env, work, "repeat count")
        try:
            times = int(render_templates(step.times, self._estimate_env_view(env)))
        except Exception as exc:
            if work.plan:
                self._plan_unknown_loop(
                    step, step.body, env, work, mult, f"repeat count is only known while running ({exc})"
                )
                return
            raise _EstimateUnknown(f"repeat count could not render: {exc}") from exc
        if times <= 0:
            if work.plan:
                work.iterations[id(step)] = work.iterations.get(id(step), 0)
            return
        certainty, note = (
            ("approximate", "repeat count depends on values assigned during the run")
            if stale
            else ("exact", None)
        )
        if work.plan:
            self._note_loop(work, step, mult * times, certainty, note)
        body_env = self._iteration_env(env, step.body)
        with work.scope(certainty, note):
            self._walk_steps(step.body, body_env, work, mult * times)
        _mark_stale(env, self._assigned_names(step.body))

    def _walk_for(
        self, step: ForStep, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        stale_input = self._reads_stale(step.in_expr, env)
        certainty, note = "exact", None
        if stale_input and not self._count_fields_fresh(step.in_expr, env):
            certainty = "approximate"
            note = "loop items depend on values assigned during the run"
        try:
            records = self._estimate_for_records(step, env)
        except _EstimateUnknown as exc:
            if not work.plan:
                raise
            inferred = self._plan_infer_for_records(step, env)
            if inferred is None:
                self._plan_unknown_loop(step, step.body, env, work, mult, str(exc))
                return
            records, certainty, note = inferred[0], "inferred", inferred[1]
            stale_input = True
        if certainty == "approximate":
            work.approximate("for input depends on values assigned during the run")
        if work.plan:
            self._note_loop(work, step, mult * len(records), certainty, note)
        with work.scope(certainty, note):
            self._walk_records(
                step.bind, records, 0, step.body, env, work, mult, stale_values=stale_input
            )
        _mark_stale(env, self._assigned_names(step.body))

    def _note_loop(
        self,
        work: _RemainingWork,
        step: Step,
        passes: int,
        certainty: str,
        note: str | None,
    ) -> None:
        key = id(step)
        work.iterations[key] = work.iterations.get(key, 0) + passes
        if certainty != "exact":
            current = work.loop_certainty.get(key, "exact")
            merged = plan_worse(current, certainty)
            work.loop_certainty[key] = merged
            if note and (key not in work.loop_notes or merged != current):
                work.loop_notes[key] = note

    def _plan_unknown_loop(
        self,
        step: Step,
        body: list[Step],
        env: dict[str, Any],
        work: _RemainingWork,
        mult: int,
        reason: str,
    ) -> None:
        """Plan mode: a loop whose pass count can't be known; count its body once."""
        work.loop_certainty[id(step)] = "unknown"
        work.loop_notes.setdefault(id(step), reason)
        if work.unknown_reason is None:
            work.unknown_reason = reason
        body_env = self._iteration_env(env, body)
        with work.scope("unknown", reason):
            self._walk_steps(body, body_env, work, mult)
        _mark_stale(env, self._assigned_names(body))

    def _plan_parallel_branches(
        self, step: ParallelStep, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        """Plan mode: list a parallel step's branch operations.

        The run executes them inside the parallel step (they never pass
        through the tick loop), so they stay out of the totals.
        """
        branches = work.child()
        depth = len(self._plan_use_chain)
        try:
            self._walk_steps(step.body, dict(env), branches, mult)
        except _EstimateUnknown:
            del self._plan_use_chain[depth:]
            return
        work.merge_side(branches, totals_unknown=False)

    def _plan_infer_for_records(
        self, step: ForStep, env: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], str] | None:
        """Records for a loop over a list a call returns, one per input item.

        Applies when the loop's input reads exactly one name that a single
        call sets, and that call was passed exactly one list: the loop is
        assumed to get one item per entry of that list (prepare_targets
        turning offsets into frequencies, say). A `gen.sample.count` that can
        be rendered wins over the list length.
        """
        sources = self._plan_call_sources
        names: set[str] = set()
        _collect_identifiers(step.in_expr, names)
        stale = env.get(_WALK_STALE_KEY, frozenset())
        produced = [name for name in names if name in sources and name in stale]
        if len(produced) != 1 or len(sources[produced[0]]) != 1:
            return None
        name = produced[0]
        source = sources[name][0]
        env_view = self._estimate_env_view(env)
        found = single_list_param(
            source.params, lambda raw: render_templates(raw, env_view)
        )
        if found is None:
            return None
        param_name, count = found
        raw = source.params.get(param_name) if isinstance(source.params, dict) else None
        given = param_name
        if isinstance(raw, str):
            simple = _IDENTIFIER_RE.fullmatch(raw.strip().removeprefix("${").removesuffix("}"))
            given = simple.group(0) if simple else raw
        note = (
            f"{name} comes from {source.label}; assumed one item per entry of "
            f"{given} ({count})"
        )
        gen = step.in_expr.get("gen") if isinstance(step.in_expr, dict) else None
        sample = gen.get("sample") if isinstance(gen, dict) else None
        if isinstance(sample, dict) and "count" in sample:
            try:
                count = int(render_templates(sample["count"], env_view))
            except Exception:
                return None
            note = f"{name} comes from {source.label}; sample of {count}"
        fields = set(step.bind) | {"value"}
        records = [
            {**{field_name: None for field_name in fields}, "index": i, "count": count, "u": 0.0}
            for i in range(count)
        ]
        return records, note

    def _replay_assign(self, step: AssignStep, env: dict[str, Any]) -> None:
        """Apply a plain `assign` to the walk's env, as the run will.

        Values that need telemetry or a call, or that read stale names,
        can't be known ahead of time: those names become stale instead.
        """
        for key, value in step.values.items():
            name = str(key)
            if self._reads_stale(value, env):
                _mark_stale(env, {name})
                continue
            try:
                env[name] = self._resolve_value(
                    value, env=self._estimate_env_view(env), live=False
                )
            except Exception:
                _mark_stale(env, {name})
                continue
            _unmark_stale(env, {name})

    def _reads_stale(self, value: Any, env: dict[str, Any]) -> bool:
        stale = env.get(_WALK_STALE_KEY)
        if not stale:
            return False
        names: set[str] = set()
        _collect_identifiers(value, names)
        return bool(names & stale)

    def _flag_if_stale(
        self, value: Any, env: dict[str, Any], work: _RemainingWork, what: str
    ) -> bool:
        """Mark `work` approximate when `value` reads a stale name; say if so."""
        if self._reads_stale(value, env):
            work.approximate(f"{what} depends on values assigned during the run")
            return True
        return False

    def _iteration_env(self, env: dict[str, Any], body: list[Step]) -> dict[str, Any]:
        """Env for a future iteration of `body`.

        Whatever the body assigns still holds an earlier iteration's value
        when that iteration starts, so those names are stale until replayed.
        """
        body_env = dict(env)
        _mark_stale(body_env, self._assigned_names(body))
        return body_env

    def _walk_records(
        self,
        bind: dict[str, str],
        records: list[Any],
        start: int,
        body: list[Step],
        env: dict[str, Any],
        work: _RemainingWork,
        mult: int,
        *,
        stale_values: bool = False,
    ) -> None:
        remaining = len(records) - start
        if remaining <= 0 or mult <= 0:
            return
        bound = frozenset(bind.values()) | {"__loop_index"}
        if remaining > 1 and not (self._count_names(body) & self._dependent_names(body, bound)):
            # No step count or sleep in the body depends on this loop's
            # variables (directly or through an assign), so every record runs
            # the same steps: count one and multiply. A full scan2d grid has
            # thousands of records and status() blocks the run loop, so
            # walking each one is not an option.
            loop_env = self._bind_walk_record(
                bind, records[start], start, env, body, stale_values=stale_values
            )
            self._walk_steps(body, loop_env, work, mult * remaining)
            return
        part = work.child()
        walked = 0
        for index in range(start, len(records)):
            if walked and time.perf_counter() > self._walk_deadline:
                # Over the walk's time budget: scale the rest from the
                # records walked so far.
                scale = (remaining - walked) / walked
                for key, n in list(part.counts.items()):
                    part.counts[key] = n + round(n * scale)
                for key, seconds in list(part.sleep_seconds.items()):
                    part.sleep_seconds[key] = seconds * (1.0 + scale)
                for key, n in list(part.sleep_rendered.items()):
                    part.sleep_rendered[key] = n + round(n * scale)
                # Keep in step with _SCALE_NOTE_RE.
                note = f"loop of {remaining} items estimated from its first {walked}"
                part.approximate(note)
                if part.plan:
                    for key, n in list(part.side_counts.items()):
                        part.side_counts[key] = n + round(n * scale)
                    for key, n in list(part.iterations.items()):
                        part.iterations[key] = n + round(n * scale)
                        if part.loop_certainty.get(key) != "unknown":
                            part.loop_certainty[key] = "approximate"
                            part.loop_notes[key] = _with_scale_note(
                                part.loop_notes.get(key), note
                            )
                    for key in (*part.counts, *part.side_counts):
                        part.note_certainty(part.steps[key], "approximate", note)
                break
            loop_env = self._bind_walk_record(
                bind, records[index], index, env, body, stale_values=stale_values
            )
            self._walk_steps(body, loop_env, part, mult)
            walked += 1
        work.merge(part)

    def _count_names(self, steps: list[Step]) -> frozenset[str]:
        """Names referenced by anything in `steps` that decides step counts.

        That is `if`/`while` conditions, `repeat` counts, `for` inputs and
        `use` args, at any depth (including used sequences), plus `sleep`
        durations, which decide time the same way. Over-approximates: every
        identifier-like token in those fields counts.
        """
        cached = self._count_names_cache.get(id(steps))
        if cached is not None and cached[0] is steps:
            return cached[1]
        names: set[str] = set()
        self._collect_count_names(steps, names, set())
        result = frozenset(names)
        self._count_names_cache[id(steps)] = (steps, result)
        return result

    def _collect_count_names(
        self, steps: list[Step], names: set[str], seen_uses: set[str]
    ) -> None:
        for step in steps:
            if getattr(step, "disabled", False):
                continue
            if isinstance(step, SleepStep):
                _collect_identifiers(step.seconds, names)
            elif isinstance(step, IfStep):
                _collect_identifiers(step.condition, names)
                self._collect_count_names(step.then_steps, names, seen_uses)
                self._collect_count_names(step.else_steps or [], names, seen_uses)
            elif isinstance(step, WhileStep):
                _collect_identifiers(step.condition, names)
                self._collect_count_names(step.body, names, seen_uses)
            elif isinstance(step, RepeatStep):
                _collect_identifiers(step.times, names)
                self._collect_count_names(step.body, names, seen_uses)
            elif isinstance(step, ForStep):
                _collect_identifiers(step.in_expr, names)
                self._collect_count_names(step.body, names, seen_uses)
            elif isinstance(step, (AtomicStep, AdaptiveStep)):
                self._collect_count_names(step.body, names, seen_uses)
            elif isinstance(step, TryStep):
                self._collect_count_names(step.body, names, seen_uses)
                self._collect_count_names(step.finally_steps, names, seen_uses)
            elif isinstance(step, UseStep):
                # Args become the used sequence's vars. They only matter when
                # its counts or sleeps refer to them; a measurement sequence
                # called per scan point with `x: ${value}` usually doesn't.
                sequence_name = str(step.sequence_id).strip()
                if sequence_name in seen_uses:
                    _collect_identifiers(step.args, names)
                    continue
                seen_uses.add(sequence_name)
                try:
                    spec = self._resolve_use_spec(step.sequence_id)
                except Exception:
                    _collect_identifiers(step.args, names)
                    continue
                nested: set[str] = set()
                self._collect_count_names(spec.steps, nested, seen_uses)
                names.update(nested)
                arg_keys = set(step.args) if isinstance(step.args, dict) else set()
                if not isinstance(step.args, dict) or nested & arg_keys:
                    _collect_identifiers(step.args, names)

    def _assigned_names(self, steps: list[Step]) -> frozenset[str]:
        """Names that running `steps` can assign (at any depth)."""
        return frozenset(self._assignments(steps))

    def _assignments(self, steps: list[Step]) -> dict[str, list[Any]]:
        """Each name `steps` can assign -> the expressions it is computed from."""
        cached = self._assigned_cache.get(id(steps))
        if cached is not None and cached[0] is steps:
            return cached[1]
        out: dict[str, list[Any]] = {}
        self._collect_assignments(steps, out, set())
        self._assigned_cache[id(steps)] = (steps, out)
        return out

    def _collect_assignments(
        self, steps: list[Step], out: dict[str, list[Any]], seen_uses: set[str]
    ) -> None:
        for step in steps:
            if getattr(step, "disabled", False):
                continue
            if isinstance(step, AssignStep):
                for key, value in step.values.items():
                    out.setdefault(str(key), []).append(value)
            elif isinstance(step, CallStep):
                for name in parallel_step_output_names(step):
                    out.setdefault(name, []).append(step.params)
            elif isinstance(step, WaitUntilStep):
                for name in ("sample", "samples", "sample_reduced"):
                    out.setdefault(name, []).append(step.raw)
            elif isinstance(step, ForStep):
                for name in step.bind.values():
                    out.setdefault(str(name), []).append(step.in_expr)
                out.setdefault("__loop_index", []).append(step.in_expr)
                self._collect_assignments(step.body, out, seen_uses)
            elif isinstance(step, IfStep):
                self._collect_assignments(step.then_steps, out, seen_uses)
                self._collect_assignments(step.else_steps or [], out, seen_uses)
            elif isinstance(step, TryStep):
                self._collect_assignments(step.body, out, seen_uses)
                self._collect_assignments(step.finally_steps, out, seen_uses)
            elif isinstance(step, (ParallelStep, AtomicStep, RepeatStep, WhileStep)):
                self._collect_assignments(step.body, out, seen_uses)
            elif isinstance(step, AdaptiveStep):
                self._collect_assignments(step.body, out, seen_uses)
                for name in step.space or {}:
                    out.setdefault(str(name), []).append(step.space)
            elif isinstance(step, UseStep):
                sequence_name = str(step.sequence_id).strip()
                if sequence_name in seen_uses:
                    continue
                seen_uses.add(sequence_name)
                try:
                    spec = self._resolve_use_spec(step.sequence_id)
                except Exception:
                    continue
                self._collect_assignments(spec.steps, out, seen_uses)

    def _dependent_names(self, body: list[Step], bound: frozenset[str]) -> set[str]:
        """`bound` plus every name the body assigns from it, transitively."""
        assignments = self._assignments(body)
        dependent = set(bound)
        changed = True
        while changed:
            changed = False
            for name, sources in assignments.items():
                if name in dependent:
                    continue
                referenced: set[str] = set()
                _collect_identifiers(sources, referenced)
                if referenced & dependent:
                    dependent.add(name)
                    changed = True
        return dependent

    def _walk_if(
        self, step: IfStep, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        ok: bool | None = None
        if not self._reads_stale(step.condition, env):
            try:
                ok = self._condition_holds(
                    step.condition, self._estimate_env_view(env), live=False
                )
            except Exception:
                ok = None
        if ok is not None:
            branch = step.then_steps if ok else (step.else_steps or [])
            self._walk_steps(branch, env, work, mult)
            return
        if work.plan:
            condition = _describe_condition(step.condition, limit=80)
            then_work = work.child("approximate", f"runs only when {condition} holds")
            else_work = work.child(
                "approximate", f"runs only when {condition} does not hold"
            )
        else:
            then_work, else_work = work.child(), work.child()
        self._walk_steps(step.then_steps, dict(env), then_work, mult)
        self._walk_steps(step.else_steps or [], dict(env), else_work, mult)
        then_key = (self._work_seconds(then_work), then_work.total)
        else_key = (self._work_seconds(else_work), else_work.total)
        chosen, other = (
            (then_work, else_work) if then_key >= else_key else (else_work, then_work)
        )
        work.merge(chosen)
        if work.plan:
            # Both branches are listed; only the longer one counts towards
            # the totals, as in the progress estimate.
            work.merge_side(other)
        work.approximate("if condition depends on run-time values; assumed the longer branch")
        _mark_stale(
            env,
            self._assigned_names(step.then_steps)
            | self._assigned_names(step.else_steps or []),
        )

    def _walk_while(
        self, step: WhileStep, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        if not self._reads_stale(step.condition, env):
            try:
                if not self._condition_holds(
                    step.condition, self._estimate_env_view(env), live=False
                ):
                    return  # skipped: exact
            except Exception:
                pass
        work.approximate("while loop assumed to run once")
        note = "while loop: passes are only known while running; counted once"
        if work.plan:
            self._note_loop(work, step, mult, "approximate", note)
        body_env = self._iteration_env(env, step.body)
        with work.scope("approximate", note):
            self._walk_steps(step.body, body_env, work, mult)
        _mark_stale(env, self._assigned_names(step.body))

    def _work_seconds(self, work: _RemainingWork) -> float:
        """Rough time of `work`, for choosing between `if` branches."""
        durations = self._step_durations
        total = 0.0
        for key, n in work.counts.items():
            rendered = work.sleep_rendered.get(key, 0)
            if rendered:
                total += work.sleep_seconds[key] + rendered * durations.sleep_overhead_s
                n -= rendered
            if n > 0:
                step = work.steps[key]
                total += n * (durations.estimate(step, step_kind(step)) or 0.0)
        return total

    def _bind_walk_record(
        self,
        bind: dict[str, str],
        record: Any,
        index: int,
        env: dict[str, Any],
        body: list[Step],
        *,
        stale_values: bool = False,
    ) -> dict[str, Any]:
        loop_env = self._iteration_env(env, body)
        try:
            self._bind_record(loop_env, bind, record, index)
        except (TypeError, KeyError) as exc:
            raise _EstimateUnknown(f"for loop items could not be estimated: {exc}") from exc
        if stale_values:
            # Items rendered from stale inputs carry stale values; only their
            # number (see _count_fields_fresh) may be trusted.
            _mark_stale(loop_env, set(bind.values()))
            _unmark_stale(loop_env, {"__loop_index"})
        else:
            _unmark_stale(loop_env, set(bind.values()) | {"__loop_index"})
        return loop_env

    def _count_fields_fresh(self, in_expr: Any, env: dict[str, Any]) -> bool:
        """Whether a `for` generator's item count avoids stale names.

        For linspace-like generators the count comes from `num` (or
        `sample.count`) alone: a stale `center` changes the values, not how
        many there are.
        """
        if not isinstance(in_expr, dict) or not isinstance(in_expr.get("gen"), dict):
            return False
        gen = in_expr["gen"]
        sample = gen.get("sample")
        if isinstance(sample, dict) and "count" in sample:
            return not self._reads_stale(sample["count"], env)
        if isinstance(gen.get("values"), list):
            return True
        for kind in self._GEN_COUNT_ONLY_KEYS:
            spec = gen.get(kind)
            if isinstance(spec, dict) and "num" in spec:
                return not self._reads_stale(spec["num"], env)
        return False

    def _note_sleep_seconds(
        self, step: SleepStep, env: dict[str, Any], work: _RemainingWork, mult: int
    ) -> None:
        self._flag_if_stale(step.seconds, env, work, "sleep duration")
        try:
            seconds = float(render_templates(step.seconds, self._estimate_env_view(env)))
        except Exception:
            return
        key = id(step)
        work.sleep_seconds[key] = work.sleep_seconds.get(key, 0.0) + mult * max(0.0, seconds)
        work.sleep_rendered[key] = work.sleep_rendered.get(key, 0) + mult

    def _estimate_env_view(self, env: dict[str, Any]) -> dict[str, Any]:
        vars_map = env.get(_WALK_VARS_KEY)
        return _build_env_view(
            env, self._vars if vars_map is None else vars_map, walk_copy=True
        )

    # Generator kinds whose element count is fixed by `num` alone: the
    # sampled values (center, span, start, stop, ...) can vary without
    # changing how many records come out. Used as a fallback when the full
    # generator spec can't be rendered yet (e.g. `center` comes from an
    # `assign` step that reads a live device and hasn't run at estimate
    # time), so the progress bar isn't hidden for something count-only
    # estimation can still answer.
    _GEN_COUNT_ONLY_KEYS = ("linspace", "logspace", "geomspace", "triangle", "centered_triangle")

    def _estimate_gen_count_only(self, value: Any, env: dict[str, Any]) -> int | None:
        if not isinstance(value, dict):
            return None
        gen = value.get("gen")
        if not isinstance(gen, dict):
            return None
        env_view = self._estimate_env_view(env)
        base_count: int | None = None
        if isinstance(gen.get("values"), list):
            # A literal list: its length is known even when its items read
            # names only set while running (`values: ["${freq_center_hz}"]`).
            base_count = len(gen["values"])
        for kind in self._GEN_COUNT_ONLY_KEYS:
            if base_count is not None:
                break
            spec = gen.get(kind)
            if not isinstance(spec, dict) or "num" not in spec:
                continue
            try:
                num = int(render_templates(spec["num"], env_view))
            except Exception:
                return None
            if num < 1:
                return None
            if kind == "triangle":
                base_count = 2 * num
            elif kind == "centered_triangle":
                base_count = 2 * num + 1
            else:
                base_count = num
            break
        if base_count is None:
            return None
        sample_spec = gen.get("sample")
        if isinstance(sample_spec, dict) and "count" in sample_spec:
            try:
                return int(render_templates(sample_spec["count"], env_view))
            except Exception:
                return None
        return base_count

    def _estimate_for_records(
        self, step: ForStep, env: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Records a not-yet-entered `for` step would iterate over.

        Generated records are cached by their rendered spec: nested loops
        re-render identical inner generators once per outer record, and a
        `scan2d` grid is expensive to rebuild each time. The cache is used
        only for counting; execution (`_execute_for_step`) always regenerates,
        so shuffled/sampled loops still get a fresh draw each time they run.
        A fresh draw has the same record count, which is all the walk needs.
        """
        env_view = self._estimate_env_view(env)
        try:
            rendered = render_templates(step.in_expr, env_view)
            serpentine_index = _serpentine_index(env)
            if not (isinstance(rendered, dict) and "gen" in rendered):
                # A plain list is cheap to turn into records; keying a cache on
                # its repr would cost more than it saves.
                return self._records_from_rendered(rendered, env_view, serpentine_index)
            key = repr(rendered)
            if "serpentine" in key and serpentine_index is not None:
                key = f"{key}|{serpentine_index % 2}"
            cached = self._estimate_records_cache.get(key)
            if cached is not None:
                return cached
            records = self._records_from_rendered(rendered, env_view, serpentine_index)
        except Exception as exc:
            count = self._estimate_gen_count_only(step.in_expr, env)
            if count is None:
                path = self._step_source_info.get(id(step))
                where = f" at {path.path}" if path else ""
                raise _EstimateUnknown(
                    f"for generator{where} could not render: {exc}"
                ) from exc
            return [
                {"value": None, "index": index, "count": count, "u": 0.0}
                for index in range(count)
            ]
        if len(self._estimate_records_cache) >= _ESTIMATE_RECORDS_CACHE_MAX:
            self._estimate_records_cache.clear()
        self._estimate_records_cache[key] = records
        return records

    def _next_step(self) -> StepResult:
        if self._pending_terminal_state is not None:
            return self._next_terminal_unwind_step()
        return self._next_step_above(0)

    def _next_step_above(self, base: int) -> StepResult:
        """The next step from the frames at stack index `base` and above.

        Returns None once those frames are done; frames below `base` are left
        alone (the terminal unwind decides what happens to them).
        """
        while len(self._stack) > base:
            frame = self._stack[-1]
            if isinstance(frame, _Frame):
                if frame.index >= len(frame.steps):
                    self._stack.pop()
                    if frame.on_exit:
                        atomic_depth_before_exit = self._atomic_depth
                        frame.on_exit()
                        if self._state != "RUNNING":
                            return None
                        if self._adaptive_observe_state is not None:
                            return _NO_STEP_READY
                        if atomic_depth_before_exit > 0 and self._atomic_depth == 0:
                            # Yield at the outermost atomic boundary BEFORE
                            # consuming another step. The RPC loop must receive
                            # pending pause/stop requests between adjacent or
                            # repeated bursts, even if no request was visible
                            # when this tick entered the atomic block.
                            return _NO_STEP_READY
                    continue
                step = frame.steps[frame.index]
                frame.index += 1
                if getattr(step, "disabled", False):
                    continue
                return step
            if isinstance(frame, _ForFrame):
                if frame.index >= len(frame.records):
                    self._stack.pop()
                    continue
                record = frame.records[frame.index]
                frame.index += 1
                self._bind_record(self._env, frame.bind, record, frame.index - 1)
                self._stack.append(_Frame(frame.body))
                continue
            if isinstance(frame, _RepeatFrame):
                if frame.remaining <= 0:
                    self._stack.pop()
                    continue
                frame.remaining -= 1
                self._stack.append(_Frame(frame.body))
                continue
            if isinstance(frame, _TryFrame):
                if frame.finalizing:
                    self._stack.pop()
                    continue
                frame.finalizing = True
                if frame.finally_steps:
                    self._stack.append(_Frame(frame.finally_steps, run_during_unwind=True))
                continue
            if isinstance(frame, _WhileFrame):
                ok = self._eval_condition(frame.condition, "while")
                if not ok:
                    self._stack.pop()
                    continue
                frame.passes += 1
                self._stack.append(_Frame(frame.body))
                continue
            if isinstance(frame, _AdaptiveFrame):
                if frame.proposal is not None:
                    return _NO_STEP_READY
                if self._adaptive_should_stop(frame):
                    self._stack.pop()
                    continue
                should_stop = getattr(frame.controller, "should_stop", None)
                if callable(should_stop) and bool(should_stop()):
                    self._stack.pop()
                    continue
                proposal = self._prepare_adaptive_proposal(frame)
                frame.proposal = proposal
                self._bind_adaptive_proposal(frame.step, proposal)
                adaptive_frame = frame

                def on_adaptive_exit() -> None:
                    self._after_adaptive_body(adaptive_frame)

                self._stack.append(
                    _Frame(
                        frame.step.body,
                        on_exit=on_adaptive_exit,
                    )
                )
                continue
        return None

    def _next_terminal_unwind_step(self) -> StepResult:
        while self._stack:
            # Frames above the innermost running `finally` body were pushed by
            # its own steps (an if branch, a for loop, a nested try): they are
            # part of the cleanup and run normally. Without this they were
            # discarded like the interrupted body, so an error skipped every
            # if/for inside `finally`.
            floor = self._innermost_unwind_body()
            if floor is not None and floor < len(self._stack) - 1:
                step = self._next_step_above(floor + 1)
                if step is not None:
                    return step
                continue
            frame = self._stack[-1]
            if isinstance(frame, _Frame):
                if frame.run_during_unwind:
                    if frame.index >= len(frame.steps):
                        self._stack.pop()
                        if frame.on_exit:
                            frame.on_exit()
                            self._sleep_until = None
                            self._wait_state = None
                            self._clear_set_context_state()
                            self._adaptive_observe_state = None
                        continue
                    step = frame.steps[frame.index]
                    frame.index += 1
                    if getattr(step, "disabled", False):
                        continue
                    return step
                self._stack.pop()
                if frame.on_exit:
                    frame.on_exit()
                    self._sleep_until = None
                    self._wait_state = None
                    self._clear_set_context_state()
                    self._adaptive_observe_state = None
                continue
            if isinstance(frame, _TryFrame):
                if frame.finalizing:
                    self._stack.pop()
                    continue
                frame.finalizing = True
                if frame.finally_steps:
                    self._stack.append(_Frame(frame.finally_steps, run_during_unwind=True))
                continue
            self._stack.pop()
        return None

    def _innermost_unwind_body(self) -> int | None:
        """Stack index of the topmost frame that runs during unwind, if any."""
        for index in range(len(self._stack) - 1, -1, -1):
            frame = self._stack[index]
            if isinstance(frame, _Frame) and frame.run_during_unwind:
                return index
        return None

    def _execute_step(self, step: Step) -> bool:
        self._current_step = type(step).__name__
        self._current_step_detail = self._format_step_detail(step)
        handler = self._resolve_step_handler(step)
        if handler is None:
            return False
        return handler(step)

    def _format_step_detail(self, step: Step) -> dict[str, Any]:
        source = self._step_source_info.get(id(step))
        return {
            "kind": source.kind if source else step_kind(step),
            "summary": source.summary if source else step_summary(step),
            "path": source.path if source else None,
            "line": source.line if source else None,
            "column": source.column if source else None,
            "source": source.source if source else None,
            "branch": source.branch if source else None,
        }

    def _update_current_step_detail(self, **values: Any) -> None:
        if self._current_step_detail is None:
            self._current_step_detail = {}
        self._current_step_detail.update(values)

    def _make_error_detail(self, message: str) -> dict[str, Any]:
        step = dict(self._current_step_detail) if self._current_step_detail else None
        detail: dict[str, Any] = {
            "message": str(message),
            "formatted": "",
            "step": step,
            "cleanup_errors": [],
        }
        detail["formatted"] = self._format_error_text(detail)
        return detail

    def _format_error_text(self, detail: dict[str, Any]) -> str:
        message = str(detail.get("message") or "sequencer error")
        step = detail.get("step")
        if not isinstance(step, dict):
            return message
        parts: list[str] = []
        summary = step.get("summary")
        if summary:
            parts.append(str(summary))
        source = step.get("source")
        line = step.get("line")
        path = step.get("path")
        branch = step.get("branch")
        if source or line or path:
            location = str(source or "sequence")
            if line is not None:
                location += f":{line}"
            if path:
                location += f" ({path})"
            parts.append(location)
        if branch:
            parts.append(f"branch {branch}")
        if not parts:
            return message
        return f"{message} [{'; '.join(parts)}]"

    @staticmethod
    def _response_error_text(resp: dict[str, Any], target: str | None = None) -> str:
        error = resp.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            code = error.get("code")
            who = f"process {target!r}" if target else "the process"
            if not message and code == "unknown_process":
                message = f"{who} is not registered with the manager"
            elif not message and code == "process_not_running":
                message = f"{who} is not running"
            if message and code:
                return f"{message} ({code})"
            if message:
                return str(message)
            if code:
                return str(code)
        if error:
            return str(error)
        return "request failed"

    def _register_step_handlers(self) -> None:
        self._step_handlers = {
            ParallelStep: self._execute_parallel_step,
            PauseStep: self._execute_pause_step,
            SleepStep: self._execute_sleep_step,
            WaitUntilStep: self._execute_wait_until_step,
            ForStep: self._execute_for_step,
            RepeatStep: self._execute_repeat_step,
            IfStep: self._execute_if_step,
            WhileStep: self._execute_while_step,
            AtomicStep: self._execute_atomic_step,
            TryStep: self._execute_try_step,
            AssignStep: self._execute_assign_step,
            SetContextStep: self._execute_set_context_step,
            UseStep: self._execute_use_step,
            AdaptiveStep: self._execute_adaptive_step,
            SetStep: self._execute_set_step,
            CallStep: self._execute_call_step,
        }

    def _resolve_step_handler(self, step: Step) -> Callable[[Any], bool] | None:
        step_type = type(step)
        cached = self._step_handlers.get(step_type)
        if cached is not None:
            return cached
        for registered_type, handler in self._step_handlers.items():
            if isinstance(step, registered_type):
                self._step_handlers[step_type] = handler
                return handler
        return None

    def _fail_step(self, message: str) -> bool:
        detail = self._make_error_detail(str(message))
        if self._pending_terminal_state is not None:
            self._note_cleanup_failure(str(message))
            return True
        self._last_error_detail = detail
        self._record_event("error", "step_failed", str(message), step=detail.get("step"))
        if self._begin_terminal_unwind("ERROR", str(message)):
            return True
        self._last_error = str(message)
        self._state = "ERROR"
        return True

    def _execute_parallel_step(self, step: ParallelStep) -> bool:
        if self._atomic_depth > 0:
            return self._fail_step("parallel is not allowed inside an atomic block")
        if self._begin_parallel is None or self._poll_parallel is None:
            return self._fail_step("parallel dispatcher is not configured")
        env = self._env_view()
        parent_path = str((self._current_step_detail or {}).get("path") or "parallel")
        plans: list[ParallelBranchPlan] = []
        target_owners: dict[tuple[str, str], int] = {}
        output_owners: dict[str, int] = {}

        try:
            for branch_index, branch in enumerate(step.body):
                if getattr(branch, "disabled", False):
                    continue
                operations = parallel_branch_operations(branch, env)
                branch_path = f"{parent_path}.parallel.do[{branch_index}]"
                branch_outputs: set[str] = set()
                branch_targets: set[tuple[str, str]] = set()
                for operation in operations:
                    operation_step = operation.step
                    branch_outputs.update(parallel_step_output_names(operation_step))
                    if isinstance(operation_step, SetStep):
                        rendered_target = str(
                            render_templates(operation_step.device, env) or ""
                        ).strip()
                        if not rendered_target:
                            raise ValueError(
                                f"{branch_path}: set.device rendered empty"
                            )
                        branch_targets.add(("device", rendered_target))
                    else:
                        device = str(
                            render_templates(operation_step.device, env) or ""
                        ).strip()
                        process = str(
                            render_templates(operation_step.process or "", env) or ""
                        ).strip()
                        if device and process:
                            raise ValueError(
                                f"{branch_path}: call may set only one of device / process"
                            )
                        if not device and not process:
                            raise ValueError(
                                f"{branch_path}: call target rendered empty"
                            )
                        branch_targets.add(
                            ("process", process) if process else ("device", device)
                        )

                for target_key in branch_targets:
                    owner = target_owners.get(target_key)
                    if owner is not None:
                        kind, target_id = target_key
                        raise ValueError(
                            f"parallel branches {owner} and {branch_index} both target "
                            f"{kind} {target_id!r}"
                        )
                    target_owners[target_key] = branch_index
                for output_name in branch_outputs:
                    owner = output_owners.get(output_name)
                    if owner is not None:
                        raise ValueError(
                            f"parallel branches {owner} and {branch_index} both write "
                            f"output {output_name!r}"
                        )
                    output_owners[output_name] = branch_index
                plans.append(
                    ParallelBranchPlan(
                        index=branch_index,
                        operations=operations,
                        env=dict(env),
                        path=branch_path,
                        atomic=isinstance(branch, AtomicStep),
                        repeat_count=(
                            parallel_repeat_count(branch, env)
                            if isinstance(branch, RepeatStep)
                            else None
                        ),
                    )
                )
        except Exception as exc:
            return self._fail_step(str(exc))

        if not plans:
            return False
        self._parallel_state = self._begin_parallel(plans)
        return True

    def _step_parallel(self) -> bool:
        state = self._parallel_state
        if state is None:
            return True
        assert self._poll_parallel is not None
        done, results = self._poll_parallel(state)
        if not done:
            return False
        self._parallel_state = None
        pending_failure = self._parallel_pending_failure
        self._parallel_pending_failure = None
        ordered = sorted(results or [], key=lambda item: item.index)
        if pending_failure is not None:
            self._pause_requested = False
            self._stop_requested = False
            self._fail_step(pending_failure)
            return True
        failures = [result for result in ordered if not result.ok]
        if failures:
            details = "; ".join(
                f"branch {result.index} ({result.path or 'parallel'}): "
                f"{result.error or 'request failed'}"
                for result in failures
            )
            self._fail_step(f"parallel failed: {details}")
            return True
        for result in ordered:
            self._env.update(result.outputs)
        return True

    def _execute_pause_step(self, step: PauseStep) -> bool:
        reason = render_templates(step.reason, self._env_view()) if step.reason else None
        self._pause_requested = True
        self._mark_pause_started(time.monotonic())
        self._state = "PAUSED"
        self._enter_pause(_pause_info(reason, "sequence", None))
        return True

    def _execute_sleep_step(self, step: SleepStep) -> bool:
        seconds = _as_float(
            render_templates(step.seconds, self._env_view()),
            "sleep: expected seconds as a number",
        )
        self._sleep_until = time.monotonic() + seconds
        self._active_sleep_s = max(0.0, seconds)
        return True

    def _execute_wait_until_step(self, step: WaitUntilStep) -> bool:
        self._start_wait_until(step.raw)
        return True

    def _execute_for_step(self, step: ForStep) -> bool:
        records = self._resolve_iterable(step.in_expr)
        self._stack.append(_ForFrame(dict(step.bind), records, 0, step.body, step=step))
        return False

    def _execute_repeat_step(self, step: RepeatStep) -> bool:
        times = _as_int(
            render_templates(step.times, self._env_view()),
            "repeat.times must be an integer",
        )
        self._stack.append(_RepeatFrame(times, step.body, step=step, total=max(0, times)))
        return False

    def _execute_if_step(self, step: IfStep) -> bool:
        ok = self._eval_condition(step.condition, "if")
        branch = step.then_steps if ok else (step.else_steps or [])
        self._stack.append(_Frame(branch))
        return False

    def _execute_while_step(self, step: WhileStep) -> bool:
        self._stack.append(_WhileFrame(step.condition, step.body, step=step))
        return False

    def _execute_atomic_step(self, step: AtomicStep) -> bool:
        self._atomic_depth += 1

        def _exit() -> None:
            self._atomic_depth -= 1

        self._stack.append(_Frame(step.body, on_exit=_exit))
        return False

    def _execute_try_step(self, step: TryStep) -> bool:
        self._stack.append(_TryFrame(step.finally_steps))
        self._stack.append(_Frame(step.body))
        return False

    def _execute_assign_step(self, step: AssignStep) -> bool:
        for key, value in step.values.items():
            self._env[str(key)] = self._resolve_value(value)
        return False

    def _execute_set_context_step(self, step: SetContextStep) -> bool:
        self._context_id += 1
        ctx_id = self._context_id
        fields = dict(render_templates(step.fields, self._env_view()))
        # Framework-owned provenance, captured now (not at dispatch time) so
        # both the async and sync paths carry this run's id. Overwrites any
        # programmatically supplied value; YAML cannot set it (parse error).
        fields[SEQUENCER_RUN_ID_FIELD] = int(self._run_id)
        try:
            streams = self._normalize_streams(step.streams)
        except Exception as e:
            return self._fail_step(f"set_context failed: {e}")

        if self._begin_set_context is not None and self._poll_set_context is not None:
            # Non-blocking path (F8): dispatch the hdf.streams.expect + all
            # per-stream stream.context.set RPCs concurrently and let the
            # tick loop poll for completion, instead of blocking here.
            self._set_context_state = self._begin_set_context(streams, ctx_id, fields)
            return True

        # Fallback: previous synchronous behavior, kept for callers/tests
        # that only wire `set_stream_context`/`expect_streams` directly.
        try:
            if streams and self._expect_streams is not None:
                self._expect_streams(streams, ctx_id)
            for device, stream in streams:
                self._set_stream_context(device, stream, ctx_id, fields)
        except Exception as e:
            return self._fail_step(f"set_context failed: {e}")
        return False

    def _execute_use_step(self, step: UseStep) -> bool:
        sequence_name = str(step.sequence_id).strip()
        if sequence_name in self._use_stack:
            cycle = " -> ".join([*self._use_stack, sequence_name])
            raise RuntimeError(f"recursive use sequence detected: {cycle}")
        spec = self._resolve_use_spec(step.sequence_id)
        merged_vars = self._merged_use_vars(spec, step.args)
        previous_vars = dict(self._vars)
        self._use_stack.append(sequence_name)

        def _restore_vars() -> None:
            self._vars = previous_vars
            if self._use_stack and self._use_stack[-1] == sequence_name:
                self._use_stack.pop()
            elif sequence_name in self._use_stack:
                self._use_stack.remove(sequence_name)

        self._vars = merged_vars
        self._stack.append(
            _Frame(
                spec.steps, on_exit=_restore_vars, saved_vars=previous_vars, use_step=step
            )
        )
        return False

    def _execute_adaptive_step(self, step: AdaptiveStep) -> bool:
        if step.constraints:
            return self._fail_step("adaptive.constraints are not supported in v1")
        rendered_controller = render_templates(step.controller, self._env_view())
        if not isinstance(rendered_controller, dict):
            return self._fail_step("adaptive.controller must render to a dict")
        rendered_space = render_templates(step.space, self._env_view())
        if not isinstance(rendered_space, dict):
            return self._fail_step("adaptive.space must render to a dict")
        controller = self._create_adaptive_controller(
            step,
            rendered_controller=rendered_controller,
            rendered_space=rendered_space,
        )
        replayed_trials = self._prepare_adaptive_study(
            step=step,
            controller=controller,
            rendered_controller=rendered_controller,
            rendered_space=rendered_space,
        )
        self._stack.append(
            _AdaptiveFrame(
                step=step,
                study_id=step.id,
                controller=controller,
                rendered_controller=rendered_controller,
                rendered_space=rendered_space,
                started_t=time.monotonic(),
                trials_completed=replayed_trials,
            )
        )
        return False

    def _execute_set_step(self, step: SetStep) -> bool:
        device = str(render_templates(step.device, self._env_view()) or "").strip()
        self._update_current_step_detail(device=device, name=step.name)
        if not device:
            return self._fail_step("set.device rendered empty")
        value = render_templates(step.value, self._env_view())
        resp = self._call_device(device, "set", {"name": step.name, "value": value})
        if not resp.get("ok", False):
            return self._fail_step(self._response_error_text(resp))
        return False

    def _dispatch_call(
        self, *, device: str, process: str | None, action: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Route a call to a device command or a process RPC."""
        if process:
            if self._call_process is None:
                return {
                    "ok": False,
                    "error": "process calls not supported (call_process not wired)",
                }
            return self._call_process(process, action, params)
        return self._call_device(device, action, params)

    def _dispatch_get_telemetry(
        self, *, device: str, process: str | None, signal: str
    ) -> dict[str, Any] | None:
        """Read the latest sample from device telemetry or process telemetry."""
        if process:
            if self._get_process_telemetry is None:
                return None
            return self._get_process_telemetry(process, signal)
        return self._get_telemetry(device, signal)

    @staticmethod
    def _telemetry_sample_age_s(sample: dict[str, Any]) -> float | None:
        """Return freshness age measured on the receiving host when available.

        Producer ``t_mono`` values are only comparable within one host.  The
        manager client supplies ``age_s`` from its local ``t_mono_recv``; prefer
        that receipt-based age so federated telemetry cannot be rejected (or
        accepted forever) because the peer hosts have different monotonic-clock
        origins.  The producer timestamp remains a compatibility fallback for
        older/custom telemetry providers that do not expose receipt age.
        """
        age_raw = sample.get("age_s")
        if isinstance(age_raw, (str, bytes, bytearray, int, float)):
            try:
                return max(0.0, float(age_raw))
            except (TypeError, ValueError):
                pass
        recv_raw = sample.get("t_mono_recv")
        if isinstance(recv_raw, (str, bytes, bytearray, int, float)):
            try:
                return max(0.0, time.monotonic() - float(recv_raw))
            except (TypeError, ValueError):
                pass
        source_raw = sample.get("t_mono")
        if isinstance(source_raw, (str, bytes, bytearray, int, float)):
            try:
                return max(0.0, time.monotonic() - float(source_raw))
            except (TypeError, ValueError):
                pass
        return None

    def _render_call_target(
        self, call_spec: dict[str, Any]
    ) -> tuple[str, str | None, str]:
        env = self._env_view()
        device = str(render_templates(call_spec.get("device", ""), env) or "").strip()
        process = str(render_templates(call_spec.get("process", ""), env) or "").strip()
        action = str(render_templates(call_spec.get("action", ""), env) or "").strip()
        if device and process:
            raise ValueError("call may set only one of device / process after rendering")
        if (not device and not process) or not action:
            raise ValueError("call target rendered empty device/process or action")
        return device, process or None, action

    def _execute_call_step(self, step: CallStep) -> bool:
        device, process, action = self._render_call_target(
            {"device": step.device, "process": step.process or "", "action": step.action}
        )
        self._update_current_step_detail(
            target_kind="process" if process else "device",
            device=device or None,
            process=process,
            action=action,
        )
        params = render_templates(step.params, self._env_view())
        resp = self._dispatch_call(
            device=device,
            process=process,
            action=action,
            params=params,
        )
        if not resp.get("ok", False):
            return self._fail_step(self._response_error_text(resp, process or device))
        if step.save_as:
            self._env[step.save_as] = resp
        if step.extract and step.assign:
            return self._fail_step("extract and assign are mutually exclusive")
        if step.extract:
            target = step.save_as or "value"
            self._env[target] = _extract_from_result(
                resp.get("result"), step.extract, label=f"extract {target}"
            )
        if step.assign:
            result = resp.get("result")
            for key, spec in step.assign.items():
                if not isinstance(spec, dict):
                    continue
                self._env[key] = _extract_from_result(
                    result, spec, label=f"assign {key}"
                )
        return False

    def _normalize_streams(self, streams: Any) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if isinstance(streams, list):
            for item in streams:
                if isinstance(item, dict):
                    device = str(item.get("device", ""))
                    stream = str(item.get("stream", ""))
                    if device and stream:
                        out.append((device, stream))
                elif isinstance(item, str):
                    if "." in item:
                        dev, stream = item.split(".", 1)
                        out.append((dev, stream))
                    elif "/" in item:
                        dev, stream = item.split("/", 1)
                        out.append((dev, stream))
        return out

    def _resolve_iterable(self, value: Any) -> list[dict[str, Any]]:
        env = self._env_view()
        return self._records_from_rendered(
            render_templates(value, env), env, _serpentine_index(self._env)
        )

    def _records_from_rendered(
        self, rendered: Any, env_view: dict[str, Any], serpentine_index: int | None
    ) -> list[dict[str, Any]]:
        """Records of a rendered `for` input (shared by run and estimate)."""
        if isinstance(rendered, dict) and "gen" in rendered:
            gen = rendered["gen"]
            if isinstance(gen, dict):
                return generate_from_gen(
                    gen, env=env_view, serpentine_index=serpentine_index
                )
        if isinstance(rendered, list):
            return self._records_from_iterable(rendered)
        return self._records_from_iterable([rendered])

    def _resolve_use_spec(self, sequence_id: str) -> SequenceSpec:
        sequence_name = str(sequence_id or "").strip()
        if not sequence_name:
            raise ValueError("use.id must not be empty")
        if self._resolve_use is None:
            raise RuntimeError(
                f"use step {sequence_name!r} requires a configured sequence library"
            )
        resolved = self._resolve_use(sequence_name)
        if not isinstance(resolved, SequenceSpec):
            raise TypeError(
                f"use step {sequence_name!r} resolver returned invalid sequence spec"
            )
        return resolved

    def _merged_use_vars(
        self,
        spec: SequenceSpec,
        args: dict[str, Any] | None,
        *,
        env: dict[str, Any] | None = None,
        base_vars: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        merged = dict(self._vars if base_vars is None else base_vars)
        merged.update(spec.vars)
        if args:
            if not isinstance(args, dict):
                raise TypeError("use.args must be a dict")
            source_env = dict(env) if isinstance(env, dict) else self._env_view()
            rendered_args = render_templates(args, source_env)
            if not isinstance(rendered_args, dict):
                raise TypeError("use.args must render to a dict")
            merged.update(rendered_args)
        return resolve_vars(merged)

    def _create_adaptive_controller(
        self,
        step: AdaptiveStep,
        *,
        rendered_controller: dict[str, Any],
        rendered_space: dict[str, Any],
    ) -> Any:
        from ..adaptive import create_adaptive_controller

        repeats = self._coerce_positive_int(
            step.observe.get("repeats", 1),
            name="adaptive.observe.repeats",
        )
        return create_adaptive_controller(
            controller_spec=rendered_controller,
            space=rendered_space,
            repeats=repeats,
        )

    def _adaptive_step_ids(self) -> list[str]:
        if self._spec is None:
            return []
        return self._collect_adaptive_step_ids(self._spec.steps, seen_use_ids=set())

    def _collect_adaptive_step_ids(
        self, steps: list[Step], *, seen_use_ids: set[str]
    ) -> list[str]:
        out: list[str] = []
        for step in steps:
            if isinstance(step, AdaptiveStep):
                out.append(step.id)
                out.extend(
                    self._collect_adaptive_step_ids(step.body, seen_use_ids=seen_use_ids)
                )
            elif isinstance(step, ForStep):
                out.extend(
                    self._collect_adaptive_step_ids(step.body, seen_use_ids=seen_use_ids)
                )
            elif isinstance(step, RepeatStep):
                out.extend(
                    self._collect_adaptive_step_ids(step.body, seen_use_ids=seen_use_ids)
                )
            elif isinstance(step, IfStep):
                out.extend(
                    self._collect_adaptive_step_ids(
                        step.then_steps, seen_use_ids=seen_use_ids
                    )
                )
                out.extend(
                    self._collect_adaptive_step_ids(
                        step.else_steps or [], seen_use_ids=seen_use_ids
                    )
                )
            elif isinstance(step, WhileStep):
                out.extend(
                    self._collect_adaptive_step_ids(step.body, seen_use_ids=seen_use_ids)
                )
            elif isinstance(step, AtomicStep):
                out.extend(
                    self._collect_adaptive_step_ids(step.body, seen_use_ids=seen_use_ids)
                )
            elif isinstance(step, ParallelStep):
                out.extend(
                    self._collect_adaptive_step_ids(step.body, seen_use_ids=seen_use_ids)
                )
            elif isinstance(step, TryStep):
                out.extend(
                    self._collect_adaptive_step_ids(step.body, seen_use_ids=seen_use_ids)
                )
                out.extend(
                    self._collect_adaptive_step_ids(
                        step.finally_steps,
                        seen_use_ids=seen_use_ids,
                    )
                )
            elif isinstance(step, UseStep):
                if step.sequence_id in seen_use_ids:
                    continue
                seen_use_ids.add(step.sequence_id)
                try:
                    spec = self._resolve_use_spec(step.sequence_id)
                except Exception:
                    continue
                out.extend(
                    self._collect_adaptive_step_ids(
                        spec.steps,
                        seen_use_ids=seen_use_ids,
                    )
                )
        return out

    def _normalize_adaptive_start_modes(
        self, raw: dict[str, Any] | None
    ) -> dict[str, str]:
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise TypeError("sequencer.start adaptive override must be a dict")
        out: dict[str, str] = {}
        for raw_key, raw_value in raw.items():
            study_id = str(raw_key).strip()
            if not study_id:
                raise TypeError("sequencer.start adaptive override keys must be non-empty")
            if not isinstance(raw_value, dict):
                raise TypeError(
                    f"sequencer.start adaptive override for {study_id!r} must be a dict"
                )
            mode = str(raw_value.get("mode", "reset") or "reset").strip().lower()
            if mode not in {"reset", "resume", "warm_start"}:
                raise ValueError(
                    f"unsupported adaptive start mode {mode!r} for {study_id!r}"
                )
            out[study_id] = mode
        return out

    def _adaptive_studies_snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for study_id, raw in self._adaptive_studies.items():
            if not isinstance(raw, dict):
                continue
            trials = raw.get("trials")
            out[study_id] = {
                "controller_kind": str(raw.get("controller_kind", "") or "") or None,
                "trial_count": len(trials) if isinstance(trials, list) else 0,
                "last_mode": str(raw.get("last_mode", "") or "") or None,
            }
        return out

    def _prepare_adaptive_study(
        self,
        *,
        step: AdaptiveStep,
        controller: Any,
        rendered_controller: dict[str, Any],
        rendered_space: dict[str, Any],
    ) -> int:
        study_id = step.id
        mode = self._adaptive_start_modes.get(study_id, "reset")
        controller_kind = str(rendered_controller.get("kind", "") or "").strip()
        reusable_trials: list[dict[str, Any]] = []
        if mode in {"resume", "warm_start"}:
            reusable_trials = self._select_reusable_adaptive_trials(
                study_id=study_id,
                controller_kind=controller_kind,
                rendered_space=rendered_space,
            )
        self._adaptive_studies[study_id] = {
            "controller_kind": controller_kind,
            "space": self._clone_adaptive_value(rendered_space),
            "trials": [self._clone_adaptive_trial(item) for item in reusable_trials],
            "last_mode": mode,
            "last_updated_mono": time.monotonic(),
        }
        replayed = 0
        for trial in reusable_trials:
            if self._replay_adaptive_trial(controller, trial):
                replayed += 1
        return replayed

    def _select_reusable_adaptive_trials(
        self,
        *,
        study_id: str,
        controller_kind: str,
        rendered_space: dict[str, Any],
    ) -> list[dict[str, Any]]:
        raw = self._adaptive_studies.get(study_id)
        if not isinstance(raw, dict):
            return []
        if str(raw.get("controller_kind", "") or "").strip() != controller_kind:
            return []
        old_space = raw.get("space")
        if not isinstance(old_space, dict):
            return []
        if set(old_space.keys()) != set(rendered_space.keys()):
            return []
        trials = raw.get("trials")
        if not isinstance(trials, list):
            return []
        out: list[dict[str, Any]] = []
        for raw_trial in trials:
            if not isinstance(raw_trial, dict) or not bool(raw_trial.get("ok")):
                continue
            if self._trial_matches_adaptive_space(raw_trial, rendered_space):
                out.append(self._clone_adaptive_trial(raw_trial))
        return out

    def _trial_matches_adaptive_space(
        self, trial: dict[str, Any], rendered_space: dict[str, Any]
    ) -> bool:
        params = trial.get("params")
        if not isinstance(params, dict):
            return False
        for name, spec in rendered_space.items():
            if not isinstance(spec, dict) or name not in params:
                return False
            raw_value = params.get(name)
            param_type = str(spec.get("type", "") or "").strip().lower()
            if param_type == "categorical":
                choices = spec.get("choices")
                if not isinstance(choices, list) or raw_value not in choices:
                    return False
                continue
            if param_type not in {"float", "int"}:
                return False
            try:
                min_raw = spec.get("min")
                max_raw = spec.get("max")
                if not isinstance(raw_value, (str, bytes, bytearray, int, float)):
                    raise TypeError
                if not isinstance(min_raw, (str, bytes, bytearray, int, float)):
                    raise TypeError
                if not isinstance(max_raw, (str, bytes, bytearray, int, float)):
                    raise TypeError
                value = float(raw_value)
                lower = float(min_raw)
                upper = float(max_raw)
            except Exception:
                return False
            if value < lower or value > upper or upper <= lower:
                return False
        return True

    def _replay_adaptive_trial(self, controller: Any, trial: dict[str, Any]) -> bool:
        params = trial.get("params")
        if not isinstance(params, dict) or not params:
            return False
        proposal = {
            "params_raw": dict(trial.get("params_raw") or params),
            "params": dict(params),
            "meta": dict(trial.get("proposal_meta") or {}),
        }
        try:
            controller.tell(proposal, self._clone_adaptive_trial(trial))
        except Exception:
            return False
        return True

    def _clone_adaptive_trial(self, trial: dict[str, Any]) -> dict[str, Any]:
        cloned = self._clone_adaptive_value(trial)
        if isinstance(cloned, dict):
            return cloned
        return {}

    def _clone_adaptive_value(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                str(key): self._clone_adaptive_value(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self._clone_adaptive_value(item) for item in value]
        return value

    def _coerce_positive_int(self, raw: Any, *, name: str) -> int:
        try:
            value = int(render_templates(raw, self._env_view()))
        except Exception as exc:
            raise TypeError(f"{name} must be an integer") from exc
        if value <= 0:
            raise ValueError(f"{name} must be > 0")
        return value

    def _adaptive_should_stop(self, frame: _AdaptiveFrame) -> bool:
        stopping = frame.step.stopping or {}
        max_trials = stopping.get("max_trials")
        if max_trials is not None:
            try:
                limit = int(render_templates(max_trials, self._env_view()))
            except Exception as exc:
                raise TypeError("adaptive.stopping.max_trials must be an integer") from exc
            if limit >= 0 and frame.trials_completed >= limit:
                return True

        max_runtime_s = stopping.get("max_runtime_s")
        if max_runtime_s is not None:
            try:
                limit_s = float(render_templates(max_runtime_s, self._env_view()))
            except Exception as exc:
                raise TypeError(
                    "adaptive.stopping.max_runtime_s must be a number"
                ) from exc
            if limit_s >= 0 and (time.monotonic() - frame.started_t) >= limit_s:
                return True

        target_score = stopping.get("target_score")
        if target_score is not None and frame.best_score is not None:
            try:
                target = float(render_templates(target_score, self._env_view()))
            except Exception as exc:
                raise TypeError(
                    "adaptive.stopping.target_score must be a number"
                ) from exc
            direction = str(
                frame.rendered_controller.get("direction", "maximize") or "maximize"
            )
            if direction == "minimize":
                if frame.best_score <= target:
                    return True
            else:
                if frame.best_score >= target:
                    return True

        patience = stopping.get("patience")
        if patience is not None:
            try:
                limit = int(render_templates(patience, self._env_view()))
            except Exception as exc:
                raise TypeError("adaptive.stopping.patience must be an integer") from exc
            if limit >= 0 and frame.no_improve_trials >= limit:
                return True

        return False

    def _prepare_adaptive_proposal(self, frame: _AdaptiveFrame) -> dict[str, Any]:
        raw = frame.controller.suggest()
        if not isinstance(raw, dict):
            raise TypeError("adaptive controller must return a dict proposal")
        params_raw = raw.get("params_raw") or {}
        if not isinstance(params_raw, dict) or not params_raw:
            raise TypeError("adaptive controller proposal must include params_raw")
        meta = raw.get("meta") or {}
        if not isinstance(meta, dict):
            raise TypeError("adaptive controller proposal meta must be a dict")
        params = self._apply_adaptive_space(frame.rendered_space, params_raw)
        return {
            "params_raw": dict(params_raw),
            "params": params,
            "meta": dict(meta),
        }

    def _apply_adaptive_space(
        self, space: dict[str, Any], params_raw: dict[str, Any]
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        for name, spec in space.items():
            if not isinstance(spec, dict):
                raise TypeError(f"adaptive.space.{name} must be a dict")
            if name not in params_raw:
                raise KeyError(f"adaptive controller proposal is missing parameter {name!r}")
            params[name] = self._coerce_adaptive_param(
                name=name,
                spec=spec,
                raw_value=params_raw[name],
            )
        return params

    def _coerce_adaptive_param(
        self,
        *,
        name: str,
        spec: dict[str, Any],
        raw_value: Any,
    ) -> Any:
        param_type = str(spec.get("type", "") or "").strip().lower()
        if param_type == "categorical":
            choices = spec.get("choices")
            if not isinstance(choices, list) or not choices:
                raise TypeError(
                    f"adaptive.space.{name}.choices must be a non-empty list"
                )
            if raw_value not in choices:
                raise ValueError(
                    f"adaptive controller proposed invalid value {raw_value!r} for {name!r}"
                )
            return raw_value

        if param_type not in {"float", "int"}:
            raise ValueError(
                f"adaptive.space.{name}.type {param_type!r} is not supported in v1"
            )

        try:
            min_raw = spec.get("min")
            max_raw = spec.get("max")
            if not isinstance(raw_value, (str, bytes, bytearray, int, float)):
                raise TypeError
            if not isinstance(min_raw, (str, bytes, bytearray, int, float)):
                raise TypeError
            if not isinstance(max_raw, (str, bytes, bytearray, int, float)):
                raise TypeError
            value = float(raw_value)
            lower = float(min_raw)
            upper = float(max_raw)
        except Exception as exc:
            raise TypeError(
                f"adaptive.space.{name} requires numeric min/max and numeric values"
            ) from exc
        if upper <= lower:
            raise ValueError(f"adaptive.space.{name} requires max > min")

        snap = bool(spec.get("snap", False))
        step = spec.get("step")
        if snap and step is not None:
            try:
                step_size = float(step)
            except Exception as exc:
                raise TypeError(f"adaptive.space.{name}.step must be numeric") from exc
            if step_size <= 0:
                raise ValueError(f"adaptive.space.{name}.step must be > 0")
            try:
                origin = float(spec.get("origin", lower))
            except Exception as exc:
                raise TypeError(f"adaptive.space.{name}.origin must be numeric") from exc
            value = origin + round((value - origin) / step_size) * step_size

        value = max(lower, min(upper, value))

        if param_type == "int":
            return int(round(value))
        return value

    def _bind_adaptive_proposal(
        self, step: AdaptiveStep, proposal: dict[str, Any]
    ) -> None:
        params = proposal.get("params") or {}
        meta = proposal.get("meta") or {}
        if not isinstance(params, dict) or not isinstance(meta, dict):
            raise TypeError("adaptive proposal params/meta must be dicts")
        source_values: dict[str, Any] = dict(params)
        source_values.update(meta)
        for source, target in step.bind.items():
            if source not in source_values:
                raise KeyError(f"adaptive proposal is missing bound field {source!r}")
            self._env[target] = source_values[source]

    def _after_adaptive_body(self, frame: _AdaptiveFrame) -> None:
        proposal = frame.proposal
        if proposal is None:
            return
        if self._adaptive_observe_uses_analysis(frame.step.observe):
            self._start_adaptive_observation(frame, proposal)
            return
        trial = self._collect_adaptive_trial(frame.step, proposal)
        self._finalize_adaptive_trial(frame, proposal, trial)

    def _adaptive_observe_uses_analysis(self, observe: dict[str, Any]) -> bool:
        metrics_spec = observe.get("metrics")
        if not isinstance(metrics_spec, dict):
            return False
        for source_spec in metrics_spec.values():
            if not isinstance(source_spec, dict):
                continue
            if str(source_spec.get("kind", "") or "").strip() == "analysis_output":
                return True
        return False

    def _start_adaptive_observation(
        self,
        frame: _AdaptiveFrame,
        proposal: dict[str, Any],
    ) -> None:
        trial: dict[str, Any] = {
            "ok": True,
            "context_id": int(self._context_id),
            "params_raw": dict(proposal.get("params_raw") or {}),
            "params": dict(proposal.get("params") or {}),
            "proposal_meta": dict(proposal.get("meta") or {}),
            "state": {},
            "metrics": {},
            "replicates": {},
            "aggregates": {},
            "score": None,
        }
        try:
            if frame.step.state:
                trial["state"] = self._collect_adaptive_state(frame.step.state)
        except Exception as exc:
            trial["ok"] = False
            trial["error"] = {"message": str(exc)}
            self._finalize_adaptive_trial(frame, proposal, trial)
            return

        metrics_spec = frame.step.observe.get("metrics")
        if not isinstance(metrics_spec, dict) or not metrics_spec:
            trial["ok"] = False
            trial["error"] = {"message": "adaptive.observe.metrics must be a non-empty dict"}
            self._finalize_adaptive_trial(frame, proposal, trial)
            return

        repeats = self._coerce_positive_int(
            frame.step.observe.get("repeats", 1),
            name="adaptive.observe.repeats",
        )
        trial["replicates"] = {str(name): [] for name in metrics_spec}
        self._adaptive_observe_state = _AdaptiveObserveState(
            frame=frame,
            proposal=proposal,
            trial=trial,
            repeats=repeats,
            metrics_spec={str(name): spec for name, spec in metrics_spec.items()},
            current_repeat=0,
            started_t=time.monotonic(),
        )

    def _step_adaptive_observation(self, now: float) -> bool:
        state = self._adaptive_observe_state
        if state is None:
            return True
        trial = state.trial
        if not bool(trial.get("ok")):
            self._adaptive_observe_state = None
            self._finalize_adaptive_trial(state.frame, state.proposal, trial)
            return True

        if state.current_repeat < state.repeats:
            try:
                if not self._collect_adaptive_repeat(state, now):
                    return False
            except Exception as exc:
                trial["ok"] = False
                trial["error"] = {"message": str(exc)}
                self._adaptive_observe_state = None
                self._finalize_adaptive_trial(state.frame, state.proposal, trial)
                return True
            return False

        try:
            metrics, aggregates = self._finalize_adaptive_metrics_from_replicates(
                trial.get("replicates") or {}
            )
            trial["metrics"] = metrics
            trial["aggregates"] = aggregates
            trial["score"] = self._compute_adaptive_score(
                state.frame.step.observe,
                metrics,
                aggregates,
            )
            if trial["score"] is None:
                raise RuntimeError("adaptive step requires a numeric score in v1")
            trial["score"] = float(trial["score"])
        except Exception as exc:
            trial["ok"] = False
            trial["error"] = {"message": str(exc)}

        self._adaptive_observe_state = None
        self._finalize_adaptive_trial(state.frame, state.proposal, trial)
        return True

    def _collect_adaptive_repeat(self, state: _AdaptiveObserveState, now: float) -> bool:
        repeat_values: dict[str, Any] = {}
        pending_analysis = False
        for name, source_spec in state.metrics_spec.items():
            if not isinstance(source_spec, dict):
                raise TypeError("adaptive source specs must be dicts")
            kind = str(source_spec.get("kind", "") or "").strip()
            if kind != "analysis_output":
                continue
            value = self._try_sample_analysis_output(source_spec, state.trial)
            if value is _NO_STEP_READY:
                pending_analysis = True
                break
            repeat_values[name] = value

        if pending_analysis:
            # Waiting on an external analysis_output publish: real wakeups
            # come from the analysis SUB socket, but bound the fallback poll
            # so the trial's own timeout_s bookkeeping (checked inside
            # _try_sample_analysis_output) is revisited at a sane cadence
            # rather than the full poll ceiling.
            state.next_check_t = now + _ADAPTIVE_OBSERVE_POLL_S
            return False
        state.next_check_t = None

        for name, source_spec in state.metrics_spec.items():
            if name in repeat_values:
                continue
            repeat_values[name] = self._sample_adaptive_source(source_spec)

        replicates = state.trial.get("replicates") or {}
        if not isinstance(replicates, dict):
            raise TypeError("adaptive trial replicates must be a dict")
        for name, value in repeat_values.items():
            bucket = replicates.setdefault(name, [])
            if not isinstance(bucket, list):
                raise TypeError("adaptive trial replicate buckets must be lists")
            bucket.append(value)
        state.current_repeat += 1
        return state.current_repeat >= state.repeats

    def _try_sample_analysis_output(
        self,
        source_spec: dict[str, Any],
        trial: dict[str, Any],
    ) -> Any:
        config = source_spec.get("config") or {}
        if not isinstance(config, dict):
            raise TypeError("adaptive analysis_output config must be a dict")
        rendered = render_templates(config, self._env_view())
        if not isinstance(rendered, dict):
            raise TypeError("adaptive analysis_output config must render to a dict")
        workspace_id = str(rendered.get("workspace_id", "") or "").strip()
        output_id = str(rendered.get("output_id", "") or "").strip()
        if not workspace_id or not output_id:
            raise ValueError(
                "adaptive analysis_output source requires workspace_id and output_id"
            )
        require_current_context = bool(rendered.get("require_current_context", True))
        timeout_s = float(rendered.get("timeout_s", 5.0) or 0.0)
        context_id = trial.get("context_id")
        current_context = int(context_id) if context_id is not None else None

        for index, payload in enumerate(list(self._analysis_outputs)):
            if not isinstance(payload, dict):
                continue
            if str(payload.get("workspace_id", "") or "").strip() != workspace_id:
                continue
            if str(payload.get("output_id", "") or "").strip() != output_id:
                continue

            payload_context = payload.get("context_id")
            if require_current_context:
                if payload_context is None:
                    continue
                try:
                    payload_context_i = int(payload_context)
                except Exception:
                    continue
                if current_context is None:
                    continue
                if payload_context_i < current_context:
                    try:
                        del self._analysis_outputs[index]
                    except Exception:
                        pass
                    return _NO_STEP_READY
                if payload_context_i != current_context:
                    continue

            try:
                matched = self._analysis_outputs[index]
                del self._analysis_outputs[index]
            except Exception:
                matched = payload
            return self._extract_analysis_output_value(matched, rendered)

        if timeout_s > 0:
            error = trial.get("error")
            if error is None:
                trial["error"] = {}
            started_mono = trial.setdefault("_observe_started_mono", time.monotonic())
            if (time.monotonic() - float(started_mono)) >= timeout_s:
                raise RuntimeError(
                    f"adaptive analysis_output timed out for {workspace_id}.{output_id}"
                )
        return _NO_STEP_READY

    def _extract_analysis_output_value(
        self,
        payload: dict[str, Any],
        config: dict[str, Any],
    ) -> Any:
        extract = config.get("extract")
        value = payload.get("value")
        if isinstance(extract, dict):
            return extract_value(
                value,
                kind=extract.get("kind", "scalar"),
                ref=extract.get("ref"),
            )
        if "value" in payload:
            return value
        return payload

    def _finalize_adaptive_trial(
        self,
        frame: _AdaptiveFrame,
        proposal: dict[str, Any],
        trial: dict[str, Any],
    ) -> None:
        trial.pop("_observe_started_mono", None)
        self._update_adaptive_tracking(frame, trial)
        self._publish_adaptive_trial_env(trial)
        try:
            if bool(trial.get("ok")) or not frame.step.fail_on_trial_error:
                frame.controller.tell(proposal, trial)
            self._store_adaptive_trial(frame, trial)
        finally:
            frame.proposal = None
            frame.trials_completed += 1

        if not bool(trial.get("ok")) and frame.step.fail_on_trial_error:
            error = trial.get("error") or {}
            message = str(error.get("message") or "adaptive trial failed")
            self._last_error = message
            self._state = "ERROR"

    def _collect_adaptive_trial(
        self,
        step: AdaptiveStep,
        proposal: dict[str, Any],
    ) -> dict[str, Any]:
        trial: dict[str, Any] = {
            "ok": True,
            "context_id": int(self._context_id),
            "params_raw": dict(proposal.get("params_raw") or {}),
            "params": dict(proposal.get("params") or {}),
            "proposal_meta": dict(proposal.get("meta") or {}),
            "state": {},
            "metrics": {},
            "replicates": {},
            "aggregates": {},
            "score": None,
        }
        try:
            if step.state:
                trial["state"] = self._collect_adaptive_state(step.state)
            metrics, replicates, aggregates = self._collect_adaptive_metrics(step.observe)
            trial["metrics"] = metrics
            trial["replicates"] = replicates
            trial["aggregates"] = aggregates
            trial["score"] = self._compute_adaptive_score(step.observe, metrics, aggregates)
            if trial["score"] is None:
                raise RuntimeError("adaptive step requires a numeric score in v1")
            try:
                trial["score"] = float(trial["score"])
            except Exception as exc:
                raise RuntimeError("adaptive score must be numeric") from exc
        except Exception as exc:
            trial["ok"] = False
            trial["error"] = {
                "message": str(exc),
            }
        return trial

    def _store_adaptive_trial(self, frame: _AdaptiveFrame, trial: dict[str, Any]) -> None:
        record = self._adaptive_studies.setdefault(
            frame.study_id,
            {
                "controller_kind": str(
                    frame.rendered_controller.get("kind", "") or ""
                ).strip(),
                "space": self._clone_adaptive_value(frame.rendered_space),
                "trials": [],
                "last_mode": self._adaptive_start_modes.get(frame.study_id, "reset"),
                "last_updated_mono": time.monotonic(),
            },
        )
        trials = record.get("trials")
        if not isinstance(trials, list):
            trials = []
            record["trials"] = trials
        trials.append(self._clone_adaptive_trial(trial))
        record["last_updated_mono"] = time.monotonic()

    def _collect_adaptive_state(self, state_spec: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, source_spec in state_spec.items():
            out[str(name)] = self._sample_adaptive_source(source_spec)
        return out

    def _collect_adaptive_metrics(
        self, observe: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, list[Any]], dict[str, dict[str, Any]]]:
        metrics_spec = observe.get("metrics")
        if not isinstance(metrics_spec, dict) or not metrics_spec:
            raise TypeError("adaptive.observe.metrics must be a non-empty dict")
        repeats = self._coerce_positive_int(
            observe.get("repeats", 1),
            name="adaptive.observe.repeats",
        )
        metrics: dict[str, Any] = {}
        replicates: dict[str, list[Any]] = {str(name): [] for name in metrics_spec}
        for _ in range(repeats):
            for raw_name, source_spec in metrics_spec.items():
                name = str(raw_name)
                replicates[name].append(self._sample_adaptive_source(source_spec))

        metrics, aggregates = self._finalize_adaptive_metrics_from_replicates(replicates)
        return metrics, replicates, aggregates

    def _finalize_adaptive_metrics_from_replicates(
        self,
        replicates: dict[str, list[Any]],
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        aggregates: dict[str, dict[str, Any]] = {}
        metrics: dict[str, Any] = {}
        for name, values in replicates.items():
            stats = self._build_adaptive_aggregates(values)
            aggregates[name] = stats
            if "mean" in stats:
                metrics[name] = stats["mean"]
            elif values:
                metrics[name] = values[-1]
            else:
                metrics[name] = None
        return metrics, aggregates

    def _build_adaptive_aggregates(self, values: list[Any]) -> dict[str, Any]:
        numeric_values: list[float] = []
        n_ok = 0
        for item in values:
            if item is None:
                continue
            n_ok += 1
            try:
                numeric_values.append(float(item))
            except Exception:
                continue

        out: dict[str, Any] = {
            "n": len(values),
            "n_ok": n_ok,
        }
        if not numeric_values:
            return out

        count = len(numeric_values)
        mean_value = statistics.fmean(numeric_values)
        std_value = statistics.stdev(numeric_values) if count > 1 else 0.0
        out.update(
            {
                "mean": mean_value,
                "std": std_value,
                "min": min(numeric_values),
                "max": max(numeric_values),
                "median": statistics.median(numeric_values),
                "sem": (std_value / math.sqrt(count)) if count > 0 else None,
            }
        )
        return out

    def _compute_adaptive_score(
        self,
        observe: dict[str, Any],
        metrics: dict[str, Any],
        aggregates: dict[str, dict[str, Any]],
    ) -> Any:
        score_spec = observe.get("score")
        env = self._env_view()
        for name, value in metrics.items():
            env[name] = value
        for name, stats in aggregates.items():
            for stat_name, stat_value in stats.items():
                env[f"{name}_{stat_name}"] = stat_value
        if score_spec is not None:
            return render_templates(score_spec, env)
        if len(metrics) == 1:
            return next(iter(metrics.values()))
        return None

    def _publish_adaptive_trial_env(self, trial: dict[str, Any]) -> None:
        metrics = trial.get("metrics") or {}
        if isinstance(metrics, dict):
            for name, value in metrics.items():
                self._env[str(name)] = value
        aggregates = trial.get("aggregates") or {}
        if isinstance(aggregates, dict):
            for name, stats in aggregates.items():
                if not isinstance(stats, dict):
                    continue
                for stat_name, stat_value in stats.items():
                    self._env[f"{name}_{stat_name}"] = stat_value
        if "score" in trial:
            self._env["score"] = trial.get("score")

    def _update_adaptive_tracking(self, frame: _AdaptiveFrame, trial: dict[str, Any]) -> None:
        score = trial.get("score")
        if score is None:
            frame.no_improve_trials += 1
            return
        try:
            score_value = float(score)
        except Exception:
            frame.no_improve_trials += 1
            return
        if frame.best_score is None:
            frame.best_score = score_value
            frame.no_improve_trials = 0
            return
        direction = str(
            frame.rendered_controller.get("direction", "maximize") or "maximize"
        )
        improved = (
            score_value < frame.best_score if direction == "minimize" else score_value > frame.best_score
        )
        if improved:
            frame.best_score = score_value
            frame.no_improve_trials = 0
        else:
            frame.no_improve_trials += 1

    def _sample_adaptive_source(self, source_spec: Any) -> Any:
        if not isinstance(source_spec, dict):
            raise TypeError("adaptive source specs must be dicts")
        kind = str(source_spec.get("kind", "") or "").strip()
        config = source_spec.get("config") or {}
        if not isinstance(config, dict):
            raise TypeError("adaptive source config must be a dict")
        rendered = render_templates(config, self._env_view())
        if not isinstance(rendered, dict):
            raise TypeError("adaptive source config must render to a dict")

        if kind == "analysis_output":
            raise RuntimeError(
                "adaptive analysis_output sources are asynchronous and must be sampled by the adaptive runtime"
            )

        if kind == "telemetry":
            return self._sample_adaptive_telemetry(rendered)

        if kind == "call":
            return self._sample_adaptive_call(rendered)

        raise ValueError(f"unsupported adaptive source kind {kind!r}")

    def _sample_adaptive_telemetry(self, config: dict[str, Any]) -> Any:
        device = str(config.get("device", "") or "").strip()
        process = str(config.get("process", "") or "").strip()
        signal = str(config.get("signal", "") or "").strip()
        if (not device and not process) or not signal:
            raise ValueError(
                "adaptive telemetry source requires device-or-process and signal"
            )
        target = process or device
        timeout_s = float(config.get("timeout_s", 0.0) or 0.0)
        max_age_s = float(config.get("max_age_s", 0.0) or 0.0)
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            sample = self._dispatch_get_telemetry(
                device=device, process=process or None, signal=signal
            )
            if sample:
                age = self._telemetry_sample_age_s(sample)
                if (not max_age_s) or (age is not None and age <= max_age_s):
                    return sample.get("value")
            if timeout_s <= 0.0 or time.monotonic() >= deadline:
                raise RuntimeError(
                    f"adaptive telemetry source timed out for {target}.{signal}"
                )
            time.sleep(0.01)

    def _sample_adaptive_call(self, config: dict[str, Any]) -> Any:
        device, process, action = self._render_call_target(config)
        params = config.get("params", {}) or {}
        if not isinstance(params, dict):
            raise TypeError("adaptive call source params must be a dict")
        resp = self._dispatch_call(
            device=device,
            process=process,
            action=action,
            params=render_templates(params, self._env_view()),
        )
        if not resp.get("ok", False):
            raise RuntimeError(str(resp.get("error", "adaptive call source failed")))
        extract = config.get("extract")
        if isinstance(extract, dict):
            return extract_value(
                resp.get("result"),
                kind=extract.get("kind", "scalar"),
                ref=extract.get("ref"),
            )
        return resp.get("result")

    def _resolve_value(
        self, value: Any, *, env: dict[str, Any] | None = None, live: bool = True
    ) -> Any:
        if env is None:
            env = self._env_view()
        if not live and isinstance(value, dict) and ("telemetry" in value or "call" in value):
            raise _EstimateUnknown("value needs live telemetry or a call")
        if isinstance(value, dict) and "telemetry" in value:
            spec = render_templates(value["telemetry"], env)
            if not isinstance(spec, dict):
                return None
            device = str(spec.get("device", ""))
            process = str(spec.get("process", ""))
            signal = str(spec.get("signal", ""))
            if (not device and not process) or not signal:
                return None
            max_age_raw = spec.get("max_age_s", 0)
            max_age = float(max_age_raw if max_age_raw is not None else 0)
            sample = self._dispatch_get_telemetry(
                device=device, process=process or None, signal=signal
            )
            if not sample:
                return None
            age = self._telemetry_sample_age_s(sample)
            if max_age and (age is None or age > max_age):
                return None
            return sample.get("value")
        if isinstance(value, dict) and "call" in value:
            call_spec = value["call"]
            if not isinstance(call_spec, dict):
                return None
            call_device, call_process, action = self._render_call_target(call_spec)
            params = call_spec.get("params", {}) or {}
            if not isinstance(params, dict):
                params = {}
            resp = self._dispatch_call(
                device=call_device,
                process=call_process,
                action=action,
                params=render_templates(params, env),
            )
            # Raise on failed call instead of silently returning
            # `resp.get("result")` (which on failure is typically None
            # or a stale/partial dict). Without this check, sequencer
            # assign / wait-until / condition values would treat a
            # failed call as a successful None reading, corrupting
            # downstream state. Mirrors _sample_adaptive_call. The outer
            # step-execution loop catches the exception and transitions
            # the sequencer to ERROR with _last_error set.
            if not resp.get("ok", False):
                target = call_process or call_device
                raise _CallFailed(
                    f"call {target}.{action} failed: "
                    f"{self._response_error_text(resp, call_process or None)}",
                    resp.get("error"),
                )
            extract = call_spec.get("extract")
            if isinstance(extract, dict):
                return _extract_from_result(
                    resp.get("result"), extract, label="extract"
                )
            return resp.get("result")
        if isinstance(value, dict):
            return {
                k: self._resolve_value(v, env=env, live=live) for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._resolve_value(v, env=env, live=live) for v in value]
        return render_templates(value, env)

    def _start_wait_until(self, raw: dict[str, Any]) -> None:
        env = self._env_view()

        def _render_float(value: Any, default: Any, name: str) -> float:
            rendered = render_templates(value if value is not None else default, env)
            return _as_float(rendered, f"wait_until.{name} must be a number")

        timeout_s = _render_float(raw.get("timeout_s", 0), 0, "timeout_s")
        # Clamp to a sane minimum: with the dynamic poll timeout (F15), an
        # `every_s` of 0 (or sub-millisecond) would otherwise have the outer
        # process loop busy-poll at ~1000Hz for the whole wait duration —
        # previously impossible since the poll was always fixed at 50ms.
        every_s = max(_render_float(raw.get("every_s", 0.1), 0.1, "every_s"), _MIN_WAIT_EVERY_S)
        stable_for_s = _render_float(raw.get("stable_for_s", 0), 0, "stable_for_s")
        sample_spec_raw = raw.get("sample", {})
        sample_spec = render_templates(sample_spec_raw, env)
        if not isinstance(sample_spec, dict):
            sample_spec = {}
        reduce_spec = raw.get("reduce")
        reduce_spec_dict = render_templates(reduce_spec, env) if isinstance(reduce_spec, dict) else None
        if not isinstance(reduce_spec_dict, dict):
            reduce_spec_dict = None
        max_samples_raw = (
            reduce_spec_dict.get("max_samples") if reduce_spec_dict is not None else None
        )
        try:
            max_samples = (
                int(render_templates(max_samples_raw, env))
                if max_samples_raw is not None
                else 10000
            )
        except Exception:
            max_samples = 10000
        max_samples = max(1, max_samples)
        condition = raw.get("condition")
        now = time.monotonic()
        self._wait_state = _WaitState(
            start_t=now,
            timeout_s=timeout_s,
            every_s=every_s,
            next_sample_t=now,
            stable_for_s=stable_for_s,
            condition=condition,
            sample_spec=sample_spec,
            reduce_spec=reduce_spec_dict,
            samples=[],
            max_samples=max_samples,
        )

    def _step_set_context(self, now: float) -> bool:
        """Tick-driven poll of a pending set_context dispatch (F8).

        Mirrors `_step_wait_until`'s shape: returns False while the step
        stays pending (re-checked on later ticks), True once it is
        resolved (all per-stream RPCs acked, or a failure/timeout is
        surfaced via `_fail_step`). The step never advances until every
        stream's ack has arrived, matching the previous blocking
        implementation's invariant.
        """
        if self._check_stop_pause():
            return False
        state = self._set_context_state
        if state is None:
            return True
        if self._poll_set_context is None:
            self._clear_set_context_state()
            return True
        finished, error = self._poll_set_context(state, now)
        if not finished:
            return False
        self._clear_set_context_state()
        if error is not None:
            self._fail_step(f"set_context failed: {error}")
        return True

    @staticmethod
    def _wait_timeout_message(ws: _WaitState) -> str:
        parts = [
            f"wait_until timed out after {ws.timeout_s:g}s",
            f"condition {_describe_condition(ws.condition)} was not met",
        ]
        if ws.last_value is None:
            if ws.telemetry_label and ws.last_age_s is not None:
                parts.append(
                    f"latest telemetry for {ws.telemetry_label} is "
                    f"{ws.last_age_s:.1f}s old (max_age_s={ws.telemetry_max_age_s or 0:g})"
                )
            elif ws.telemetry_label:
                limit = (
                    f"signal not found or older than max_age_s={ws.telemetry_max_age_s:g}"
                    if ws.telemetry_max_age_s
                    else "signal not found"
                )
                parts.append(f"no telemetry for {ws.telemetry_label} ({limit})")
            else:
                parts.append("no sample was received")
        else:
            seen = f"last sample {_describe_condition(ws.last_value, 80)}"
            if ws.last_age_s is not None:
                seen += f" ({ws.last_age_s:.1f}s old)"
            parts.append(seen)
        if ws.last_call_error:
            parts.append(f"last sample call failed: {ws.last_call_error}")
        return "; ".join(parts)

    def _step_wait_until(self, now: float) -> bool:
        if self._check_stop_pause():
            return False
        ws = self._wait_state
        if ws is None:
            return True
        if ws.timeout_s and (now - ws.start_t) > ws.timeout_s:
            self._wait_state = None
            self._fail_step(self._wait_timeout_message(ws))
            return True
        if now < ws.next_sample_t:
            return False

        try:
            sample = self._resolve_value(ws.sample_spec)
        except _CallFailed as exc:
            # Wrong target/action/parameters will not fix themselves: fail
            # now. Anything else (timeout, process not running yet) may
            # clear, so keep polling and report it if the wait times out.
            if exc.permanent:
                self._wait_state = None
                self._fail_step(f"wait_until sample {exc}")
                return True
            ws.last_call_error = str(exc)
            ws.next_sample_t = now + ws.every_s
            return False
        ws.last_call_error = None
        ws.last_value = sample
        ws.last_age_s = None
        sample_ts = None
        if isinstance(ws.sample_spec, dict) and "telemetry" in ws.sample_spec:
            spec = ws.sample_spec.get("telemetry", {})
            if isinstance(spec, dict):
                device = str(spec.get("device", ""))
                process = str(spec.get("process", ""))
                signal = str(spec.get("signal", ""))
                if (device or process) and signal:
                    ws.telemetry_label = f"{device or process}.{signal}"
                    max_age_raw = spec.get("max_age_s")
                    try:
                        ws.telemetry_max_age_s = (
                            float(max_age_raw) if max_age_raw else None
                        )
                    except (TypeError, ValueError):
                        ws.telemetry_max_age_s = None
                    cached = self._dispatch_get_telemetry(
                        device=device, process=process or None, signal=signal
                    )
                    if isinstance(cached, dict):
                        ws.last_age_s = self._telemetry_sample_age_s(cached)
                        try:
                            t_mono_raw = cached.get("t_mono_recv")
                            if not isinstance(
                                t_mono_raw, (str, bytes, bytearray, int, float)
                            ):
                                t_mono_raw = cached.get("t_mono")
                            if not isinstance(t_mono_raw, (str, bytes, bytearray, int, float)):
                                raise TypeError
                            sample_ts = float(t_mono_raw)
                        except Exception:
                            sample_ts = None
        if sample_ts is None:
            ws.samples.append((now, sample))
        else:
            last_ts = ws.samples[-1][0] if ws.samples else None
            if last_ts != sample_ts:
                ws.samples.append((sample_ts, sample))

        reduce_value = sample
        method = str((ws.reduce_spec or {}).get("method", "mean"))
        if ws.reduce_spec:
            window_s = float(ws.reduce_spec.get("window_s", 0))
            if window_s:
                ws.samples = [(t, v) for t, v in ws.samples if (now - t) <= window_s]
        if len(ws.samples) > ws.max_samples:
            del ws.samples[: len(ws.samples) - ws.max_samples]
        if ws.reduce_spec:
            values = [v for _, v in ws.samples if v is not None]
            if values:
                if method == "mean":
                    reduce_value = sum(values) / len(values)
                elif method == "min":
                    reduce_value = min(values)
                elif method == "max":
                    reduce_value = max(values)
                else:
                    reduce_value = values[-1]

        self._env["sample"] = sample
        self._env["samples"] = [v for _, v in ws.samples]
        self._env["sample_reduced"] = reduce_value

        ok = self._eval_condition(ws.condition, "wait_until", polling=True)

        if ok:
            if ws.stable_for_s:
                if ws.stable_since is None:
                    ws.stable_since = now
                if (now - ws.stable_since) >= ws.stable_for_s:
                    self._wait_state = None
                    return True
            else:
                self._wait_state = None
                return True
        else:
            ws.stable_since = None

        ws.next_sample_t = now + ws.every_s
        return False
