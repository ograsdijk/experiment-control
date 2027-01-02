from __future__ import annotations

import argparse
import json
import operator
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..capabilities import capabilities_payload, method, param
from ..rules.rules_common import (
    TelemetryBinding,
    parse_on_unknown,
    parse_severity,
    parse_telemetry_bindings,
    parse_version,
)
from ..sequencer.eval import eval_condition, render_templates, to_attrdict
from ..types import MemberSpec
from ..utils.cli_args import (
    add_heartbeat_args,
    add_manager_args,
    add_process_id_arg,
    add_rpc_timeout_arg,
)
from ..utils.config_parsing import (
    ConfigError,
    normalize_list,
    optional_dict,
    require_dict,
    require_list_of_dicts,
    require_str,
)
from ..utils.process_state import PROCESS_STATE_FILE_ENV
from ..utils.responses import is_response_ok
from ..utils.rpc_dispatch import RpcDispatchRegistry
from ..utils.value_coercion import coerce_bool, coerce_float, coerce_int
from ..utils.yaml_helpers import load_yaml_file
from .manager_client_helper import ManagerClientHelper
from .process_base import ManagedProcessBase

Json = dict[str, Any]


_TRACE_COMPARATORS: dict[str, Callable[[Any, Any], bool]] = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "ge": operator.ge,
    "lt": operator.lt,
    "le": operator.le,
    "abs_lt": lambda left, right: abs(left) < right,
}


@dataclass(frozen=True)
class CommandAction:
    device_id: str
    action: str
    params: dict[str, Any]
    timeout_s: float | None
    retries: int


@dataclass(frozen=True)
class ProcessAction:
    process_id: str
    action: str
    params: dict[str, Any]
    timeout_s: float | None
    retries: int


# Sequencer actions that take a reason: the watchdog says which rule tripped.
_TRIP_CONTEXT_ACTIONS = frozenset({"sequencer.pause", "sequencer.stop"})


def _with_trip_context(
    action: "ProcessAction", *, watchdog_id: str, rule: "WatchdogRule", trip_id: str
) -> dict[str, Any]:
    """Params for a process action, plus the trip context for sequencer
    pause/stop so the sequencer can show who paused it and why. Values set in
    the rule's YAML take precedence; other actions get their params as is
    (they may not accept extra keys)."""
    params = dict(action.params or {})
    if action.action not in _TRIP_CONTEXT_ACTIONS:
        return params
    params.setdefault("reason", rule.message or f"watchdog rule {rule.name!r} tripped")
    params.setdefault("source", "watchdog")
    params.setdefault(
        "trigger",
        {
            "watchdog_id": watchdog_id,
            "rule": rule.name,
            "severity": rule.severity,
            "trip_id": trip_id,
        },
    )
    return params


def _action_status_payload(action: CommandAction | ProcessAction) -> dict[str, Any]:
    """Serialize an action for the watchdog status RPC (device vs process)."""
    payload: dict[str, Any] = {
        "action": action.action,
        "params": action.params,
        "timeout_s": action.timeout_s,
        "retries": action.retries,
    }
    if isinstance(action, ProcessAction):
        payload["process_id"] = action.process_id
    else:
        payload["device_id"] = action.device_id
    return payload


def _condition_trace_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_condition_trace_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _condition_trace_value(item) for key, item in value.items()}
    return str(value)


def _condition_comparison_trace(
    operator_name: str, operands: Any, env: Json
) -> Json:
    left_raw, right_raw = operands
    left = render_templates(left_raw, env)
    right = render_templates(right_raw, env)
    result = bool(_TRACE_COMPARATORS[operator_name](left, right))
    return {
        "kind": "comparison",
        "operator": operator_name,
        "result": result,
        "left": _condition_trace_value(left),
        "right": _condition_trace_value(right),
    }


def _condition_group_result(operator_name: str, children: list[Json]) -> bool | None:
    results = [child.get("result") for child in children]
    if operator_name == "and":
        if any(result is False for result in results):
            return False
        return None if any(result is None for result in results) else True
    if any(result is True for result in results):
        return True
    return None if any(result is None for result in results) else False


def _safe_condition_evaluation_trace(condition: Any, env: Json) -> Json:
    try:
        return _condition_evaluation_trace(condition, env)
    except Exception as exc:
        return {"kind": "error", "result": None, "error": str(exc) or repr(exc)}


def _condition_evaluation_trace(condition: Any, env: Json) -> Json:
    if isinstance(condition, dict):
        if "always" in condition:
            resolved = render_templates(condition["always"], env)
            return {
                "kind": "always",
                "result": bool(resolved),
                "resolved": _condition_trace_value(resolved),
            }
        for operator_name in _TRACE_COMPARATORS:
            if operator_name in condition:
                return _condition_comparison_trace(
                    operator_name, condition[operator_name], env
                )
        for operator_name in ("and", "or"):
            if operator_name in condition:
                children = [
                    _safe_condition_evaluation_trace(child, env)
                    for child in condition[operator_name]
                ]
                return {
                    "kind": "group",
                    "operator": operator_name,
                    "result": _condition_group_result(operator_name, children),
                    "children": children,
                }
        if "not" in condition:
            child = _safe_condition_evaluation_trace(condition["not"], env)
            child_result = child.get("result")
            return {
                "kind": "not",
                "result": None if child_result is None else not bool(child_result),
                "children": [child],
            }
        return {"kind": "value", "result": False, "resolved": condition}

    resolved = render_templates(condition, env)
    return {
        "kind": "value",
        "result": bool(resolved),
        "resolved": _condition_trace_value(resolved),
    }


@dataclass(frozen=True)
class WatchdogArm:
    condition: Any
    disarm_condition: Any | None
    disarm_on_trigger: bool


@dataclass(frozen=True)
class WatchdogConfirmation:
    """Distinct manager telemetry samples required before a rule trips."""

    sample_aliases: tuple[str, ...]
    consecutive_samples: int
    branch_conditions: dict[str, Any]


@dataclass(frozen=True)
class WatchdogRule:
    name: str
    severity: str
    message: str | None
    telemetry: list[TelemetryBinding]
    condition: Any
    stable_for_s: float
    cooldown_s: float
    latch: bool
    on_unknown: str
    actions: list[CommandAction | ProcessAction]
    arm: WatchdogArm | None = None
    confirmation: WatchdogConfirmation | None = None


@dataclass(frozen=True)
class WatchdogRuleset:
    watchdog_id: str
    rules: list[WatchdogRule]
    enabled: bool = True


@dataclass
class WatchdogEntry:
    ruleset: WatchdogRuleset
    enabled: bool


@dataclass
class RuleState:
    stable_since_mono: float | None = None
    last_trigger_mono: float | None = None
    latched: bool = False
    armed: bool = False
    last_evaluated_mono: float | None = None
    alarm: bool | None = None
    unknown: bool | None = None
    snapshot: Json | None = None
    condition_evaluation: Json | None = None
    active_trip_id: str | None = None
    active_trip_recovered: bool = False
    # Most recent remediation chain. This intentionally survives recovery/latch
    # clearing so operators can see whether the last safety action fully ran.
    last_action_chain: Json | None = None
    # Per-alias state permits an ``any_sample_aliases`` guard to require a
    # consecutive streak from one source, rather than combining gauges.
    confirmation: Json | None = None


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser("experiment_control watchdog")
    add_manager_args(p)
    add_process_id_arg(p, default="watchdog", flags=("--process-id", "--id"))
    add_rpc_timeout_arg(p, default_ms=2000)
    add_heartbeat_args(p, default_period_s=1.0)
    p.add_argument("--rules", action="append", default=[])
    p.add_argument("--rules-dir", default=None)
    p.add_argument("--tick-s", type=float, default=0.5)
    return p.parse_args(argv)


def _parse_watchdog_defaults(
    obj: dict[str, Any],
) -> tuple[float, float, float, bool, str]:
    defaults = optional_dict(obj.get("defaults"), path=["defaults"])
    defaults_max_age = coerce_float(defaults.get("max_age_s"), default=2.0)
    defaults_stable = coerce_float(defaults.get("stable_for_s"), default=0.0)
    defaults_cooldown = coerce_float(defaults.get("cooldown_s"), default=5.0)
    defaults_latch = coerce_bool(defaults.get("latch"), default=False)
    defaults_on_unknown = parse_on_unknown(
        defaults.get("on_unknown"), path=["defaults", "on_unknown"], default="ignore"
    )
    return (
        defaults_max_age,
        defaults_stable,
        defaults_cooldown,
        defaults_latch,
        defaults_on_unknown,
    )


def _parse_watchdog_arm(
    *, rule_raw: dict[str, Any], rule_index: int
) -> WatchdogArm | None:
    raw = rule_raw.get("arm")
    if raw is None:
        return None
    arm = require_dict(raw, path=["rules", rule_index, "arm"])
    if "condition" not in arm:
        raise ConfigError(
            path=f"rules[{rule_index}].arm.condition", message="condition is required"
        )
    disarm_condition = arm.get("disarm_condition")
    disarm_on_trigger = coerce_bool(arm.get("disarm_on_trigger"), default=False)
    return WatchdogArm(
        condition=arm.get("condition"),
        disarm_condition=disarm_condition,
        disarm_on_trigger=disarm_on_trigger,
    )


def _parse_watchdog_confirmation(
    *, rule_raw: dict[str, Any], rule_index: int, telemetry: list[TelemetryBinding]
) -> WatchdogConfirmation | None:
    raw = rule_raw.get("confirmation")
    if raw is None:
        return None
    obj = require_dict(raw, path=["rules", rule_index, "confirmation"])
    any_raw = obj.get("any")
    aliases: tuple[str, ...]
    branch_conditions: dict[str, Any]
    if any_raw is None:
        sample_alias = require_str(
            obj.get("sample_alias"),
            path=["rules", rule_index, "confirmation", "sample_alias"],
        )
        aliases = (sample_alias,)
        branch_conditions = {}
    else:
        if "sample_alias" in obj:
            raise ConfigError(
                path=f"rules[{rule_index}].confirmation",
                message="use sample_alias or any, not both",
            )
        branches = normalize_list(
            any_raw, path=["rules", rule_index, "confirmation", "any"]
        )
        if not branches or not all(isinstance(branch, dict) for branch in branches):
            raise ConfigError(
                path=f"rules[{rule_index}].confirmation.any",
                message="must be a non-empty list of objects",
            )
        aliases_list: list[str] = []
        branch_conditions = {}
        for branch_index, branch_raw in enumerate(branches):
            branch = require_dict(
                branch_raw, path=["rules", rule_index, "confirmation", "any", branch_index]
            )
            alias = require_str(
                branch.get("sample_alias"),
                path=["rules", rule_index, "confirmation", "any", branch_index, "sample_alias"],
            )
            if "condition" not in branch:
                raise ConfigError(
                    path=f"rules[{rule_index}].confirmation.any[{branch_index}].condition",
                    message="condition is required",
                )
            aliases_list.append(alias)
            branch_conditions[alias] = branch["condition"]
        aliases = tuple(aliases_list)
    if len(set(aliases)) != len(aliases):
        raise ConfigError(
            path=f"rules[{rule_index}].confirmation",
            message="sample aliases must be unique",
        )
    telemetry_aliases = {binding.alias for binding in telemetry}
    unknown_aliases = set(aliases) - telemetry_aliases
    if unknown_aliases:
        raise ConfigError(
            path=f"rules[{rule_index}].confirmation",
            message=f"sample alias is not a telemetry input: {sorted(unknown_aliases)!r}",
        )
    consecutive_samples = coerce_int(obj.get("consecutive_samples"), default=0)
    if consecutive_samples <= 0:
        raise ConfigError(
            path=f"rules[{rule_index}].confirmation.consecutive_samples",
            message="must be a positive integer",
        )
    return WatchdogConfirmation(
        sample_aliases=aliases,
        consecutive_samples=consecutive_samples,
        branch_conditions=branch_conditions,
    )


def _parse_watchdog_actions(
    *,
    rule_raw: dict[str, Any],
    rule_index: int,
) -> list[CommandAction | ProcessAction]:
    actions_raw = normalize_list(rule_raw.get("actions"), path=["rules", rule_index, "actions"])
    if not actions_raw:
        raise ConfigError(path=f"rules[{rule_index}].actions", message="actions are required")
    actions: list[CommandAction | ProcessAction] = []
    for action_index, action_raw in enumerate(actions_raw):
        if not isinstance(action_raw, dict):
            raise ConfigError(
                path=f"rules[{rule_index}].actions[{action_index}]",
                message="must be an object/dict",
            )
        has_command = "command" in action_raw
        has_process = "process" in action_raw
        if has_command == has_process:
            raise ConfigError(
                path=f"rules[{rule_index}].actions[{action_index}]",
                message="each action must be exactly one of 'command' or 'process'",
            )
        kind = "command" if has_command else "process"
        spec = require_dict(
            action_raw.get(kind),
            path=["rules", rule_index, "actions", action_index, kind],
        )
        # Shared fields (both command and process actions): the RPC verb,
        # params, per-call timeout, retry count.
        action = require_str(
            spec.get("action"),
            path=["rules", rule_index, "actions", action_index, kind, "action"],
        )
        params = spec.get("params", {}) or {}
        if not isinstance(params, dict):
            raise ConfigError(
                path=f"rules[{rule_index}].actions[{action_index}].{kind}.params",
                message="params must be a dict",
            )
        timeout_s = spec.get("timeout_s")
        timeout_s_val = None if timeout_s is None else float(timeout_s)
        retries = coerce_int(spec.get("retries"), default=0)
        if retries < 0:
            retries = 0
        if kind == "command":
            device_id = require_str(
                spec.get("device_id"),
                path=["rules", rule_index, "actions", action_index, "command", "device_id"],
            )
            actions.append(
                CommandAction(
                    device_id=device_id,
                    action=action,
                    params=params,
                    timeout_s=timeout_s_val,
                    retries=retries,
                )
            )
        else:
            process_id = require_str(
                spec.get("process_id"),
                path=["rules", rule_index, "actions", action_index, "process", "process_id"],
            )
            actions.append(
                ProcessAction(
                    process_id=process_id,
                    action=action,
                    params=params,
                    timeout_s=timeout_s_val,
                    retries=retries,
                )
            )
    return actions


def _parse_watchdog_rule(
    *,
    rule_raw: dict[str, Any],
    rule_index: int,
    watchdog_id: str,
    seen_rules: set[str],
    defaults_max_age: float,
    defaults_stable: float,
    defaults_cooldown: float,
    defaults_latch: bool,
    defaults_on_unknown: str,
) -> WatchdogRule:
    name = require_str(rule_raw.get("name"), path=["rules", rule_index, "name"])
    if name in seen_rules:
        raise ConfigError(
            path=f"rules[{rule_index}].name",
            message=f"duplicate rule {name!r} in watchdog {watchdog_id!r}",
        )
    seen_rules.add(name)
    severity = parse_severity(rule_raw.get("severity"), path=["rules", rule_index, "severity"])
    message = rule_raw.get("message")
    if message is not None and not isinstance(message, str):
        message = str(message)
    inputs = optional_dict(rule_raw.get("inputs"), path=["rules", rule_index, "inputs"])
    telemetry = parse_telemetry_bindings(
        inputs,
        path=["rules", rule_index, "inputs"],
        default_max_age_s=defaults_max_age,
        require_nonempty=True,
    )
    if "condition" not in rule_raw:
        raise ConfigError(path=f"rules[{rule_index}].condition", message="condition is required")
    condition = rule_raw.get("condition")
    stable_for_s = coerce_float(rule_raw.get("stable_for_s"), default=defaults_stable)
    cooldown_s = coerce_float(rule_raw.get("cooldown_s"), default=defaults_cooldown)
    latch = coerce_bool(rule_raw.get("latch"), default=defaults_latch)
    on_unknown = parse_on_unknown(
        rule_raw.get("on_unknown"),
        path=["rules", rule_index, "on_unknown"],
        default=defaults_on_unknown,
    )
    arm = _parse_watchdog_arm(rule_raw=rule_raw, rule_index=rule_index)
    confirmation = _parse_watchdog_confirmation(
        rule_raw=rule_raw, rule_index=rule_index, telemetry=telemetry
    )
    actions = _parse_watchdog_actions(rule_raw=rule_raw, rule_index=rule_index)
    return WatchdogRule(
        name=name,
        severity=severity,
        message=message,
        telemetry=telemetry,
        condition=condition,
        stable_for_s=max(0.0, float(stable_for_s)),
        cooldown_s=max(0.0, float(cooldown_s)),
        latch=latch,
        on_unknown=on_unknown,
        actions=actions,
        arm=arm,
        confirmation=confirmation,
    )


def _parse_watchdog_rules(
    *,
    rules_raw: list[dict[str, Any]],
    watchdog_id: str,
    defaults_max_age: float,
    defaults_stable: float,
    defaults_cooldown: float,
    defaults_latch: bool,
    defaults_on_unknown: str,
    source: str,
) -> list[WatchdogRule]:
    seen_rules: set[str] = set()
    rules: list[WatchdogRule] = []
    for i, rule_raw in enumerate(rules_raw):
        try:
            rules.append(
                _parse_watchdog_rule(
                    rule_raw=rule_raw,
                    rule_index=i,
                    watchdog_id=watchdog_id,
                    seen_rules=seen_rules,
                    defaults_max_age=defaults_max_age,
                    defaults_stable=defaults_stable,
                    defaults_cooldown=defaults_cooldown,
                    defaults_latch=defaults_latch,
                    defaults_on_unknown=defaults_on_unknown,
                )
            )
        except ConfigError as e:
            raise ValueError(f"{source}: {e}") from None
    return rules


def _parse_ruleset(raw: Any, *, source: str) -> WatchdogRuleset:
    obj = require_dict(raw, path=[])
    parse_version(obj, allow_type=False)
    watchdog_id = require_str(obj.get("watchdog_id"), path=["watchdog_id"])
    # Load-time default for this ruleset's enabled state. Purely a starting
    # point for WatchdogEntry.enabled -- runtime RPCs (watchdog.enable/
    # disable/enable_all/disable_all) still control it after the process is
    # up, same as a ruleset that omits this key (defaults True, matching
    # pre-existing behavior for every ruleset that doesn't set it).
    enabled = coerce_bool(obj.get("enabled"), default=True)
    (
        defaults_max_age,
        defaults_stable,
        defaults_cooldown,
        defaults_latch,
        defaults_on_unknown,
    ) = _parse_watchdog_defaults(obj)

    rules_raw = require_list_of_dicts(obj.get("rules"), path=["rules"])
    rules = _parse_watchdog_rules(
        rules_raw=rules_raw,
        watchdog_id=watchdog_id,
        defaults_max_age=defaults_max_age,
        defaults_stable=defaults_stable,
        defaults_cooldown=defaults_cooldown,
        defaults_latch=defaults_latch,
        defaults_on_unknown=defaults_on_unknown,
        source=source,
    )
    return WatchdogRuleset(watchdog_id=watchdog_id, rules=rules, enabled=enabled)


def _load_ruleset(path: Path) -> WatchdogRuleset:
    raw = load_yaml_file(path)
    return _parse_ruleset(raw, source=str(path))


def collect_rulesets(paths: list[Path]) -> list[WatchdogRuleset]:
    rulesets: list[WatchdogRuleset] = []
    for path in paths:
        rulesets.append(_load_ruleset(path))
    return rulesets


def resolve_rule_paths(
    *,
    rules: str | Path | list[str | Path] | None = None,
    rules_dir: str | Path | None = None,
) -> list[Path]:
    """Same semantics as ``experiment_control.processes.interlock.resolve_rule_paths``.

    Each `rules` entry is expanduser+resolve'd; `rules_dir` is globbed for
    ``*.yml`` and ``*.yaml`` in sorted order. Returns an empty list if neither
    is provided.
    """
    paths: list[Path] = []
    if rules is not None:
        items: list[str | Path]
        if isinstance(rules, (str, Path)):
            items = [rules]
        else:
            items = list(rules)
        for raw in items:
            paths.append(Path(str(raw)).expanduser().resolve())
    if rules_dir is not None:
        rules_dir_path = Path(str(rules_dir)).expanduser().resolve()
        for path in sorted(rules_dir_path.glob("*.yml")) + sorted(rules_dir_path.glob("*.yaml")):
            paths.append(path)
    return paths


def _normalize_rulesets_arg(
    *,
    rulesets: list[WatchdogRuleset] | None,
    rules: str | Path | list[str | Path] | None,
    rules_dir: str | Path | None,
) -> list[WatchdogRuleset]:
    if rulesets is not None:
        if rules is not None or rules_dir is not None:
            raise ValueError(
                "pass either rulesets= or rules=/rules_dir=, not both"
            )
        return rulesets
    paths = resolve_rule_paths(rules=rules, rules_dir=rules_dir)
    if not paths:
        raise ValueError(
            "no rules provided: pass rulesets=, rules=, or rules_dir="
        )
    return collect_rulesets(paths)


# Backwards-compat alias for the canonical predicate. New code should import
# is_response_ok from experiment_control.utils.responses directly.
_resp_ok = is_response_ok


def _resolve_watchdog_bindings(
    rule: WatchdogRule,
    *,
    telemetry_getter: Callable[[str, str], dict[str, Any] | None],
    now_mono: float,
) -> tuple[Json, Json, bool]:
    env: Json = {"params": to_attrdict({})}
    snapshot: Json = {}
    unknown = False
    for binding in rule.telemetry:
        entry, alias_env, is_unknown = _resolve_watchdog_binding(
            binding=binding,
            telemetry_getter=telemetry_getter,
            now_mono=now_mono,
        )
        if alias_env is not None:
            env[binding.alias] = alias_env
        if is_unknown:
            unknown = True
        snapshot[binding.alias] = entry
    return env, snapshot, unknown


def _resolve_watchdog_binding_age_s(sample: dict[str, Any], *, now_mono: float) -> float | None:
    age_s = sample.get("age_s")
    if age_s is not None:
        return float(age_s)
    t_mono = sample.get("t_mono")
    if t_mono is None:
        return None
    return now_mono - float(t_mono)


def _resolve_watchdog_binding(
    *,
    binding: TelemetryBinding,
    telemetry_getter: Callable[[str, str], dict[str, Any] | None],
    now_mono: float,
) -> tuple[Json, Json | None, bool]:
    sample = telemetry_getter(binding.device_id, binding.signal)
    entry: Json = {
        "device": binding.device_id,
        "signal": binding.signal,
        "max_age_s": binding.max_age_s,
    }
    if sample is None:
        entry.update({"value": None, "quality": "MISSING", "age_s": None, "ok": False})
        if not binding.required:
            return (
                entry,
                to_attrdict(
                    {
                        "value": None,
                        "age_s": None,
                        "quality": "MISSING",
                        "device": binding.device_id,
                        "signal": binding.signal,
                        "ok": False,
                    }
                ),
                False,
            )
        return entry, None, binding.required

    age_s = _resolve_watchdog_binding_age_s(sample, now_mono=now_mono)
    quality = sample.get("quality")
    entry.update(
        {
            "value": sample.get("value"),
            "quality": quality,
            "age_s": age_s,
            "t_mono_recv": sample.get("t_mono_recv"),
        }
    )
    ok = quality == "OK" and age_s is not None and age_s <= binding.max_age_s
    entry["ok"] = ok
    if not ok:
        if not binding.required:
            return (
                entry,
                to_attrdict(
                    {
                        "value": None,
                        "age_s": age_s,
                        "quality": quality,
                        "device": binding.device_id,
                        "signal": binding.signal,
                        "ok": False,
                    }
                ),
                False,
            )
        return entry, None, binding.required
    alias_env: Json = to_attrdict(
        {
            "value": sample.get("value"),
            "age_s": age_s,
            "quality": quality,
            "device": binding.device_id,
            "signal": binding.signal,
            "ok": True,
        }
    )
    return entry, alias_env, False


def _evaluate_watchdog_alarm(
    *,
    rule: WatchdogRule,
    env: Json,
    unknown: bool,
    on_condition_error: Callable[[BaseException], None] | None = None,
) -> tuple[bool, Json]:
    condition_evaluation = _safe_condition_evaluation_trace(rule.condition, env)
    if unknown:
        condition_evaluation["result"] = None
        condition_evaluation["unknown"] = True
        return rule.on_unknown == "trigger", condition_evaluation
    try:
        alarm = bool(eval_condition(rule.condition, env))
        condition_evaluation["result"] = alarm
        return alarm, condition_evaluation
    except Exception as e:
        condition_evaluation["result"] = None
        condition_evaluation["error"] = str(e) or repr(e)
        if on_condition_error is not None:
            try:
                on_condition_error(e)
            except Exception:
                # Diagnostic callback failure must not affect rule eval.
                pass
        return False, condition_evaluation


def _evaluate_watchdog_condition(
    condition: Any,
    env: Json,
    *,
    unknown: bool,
    on_condition_error: Callable[[BaseException], None] | None = None,
) -> bool:
    if unknown:
        return False
    try:
        return bool(eval_condition(condition, env))
    except Exception as e:
        if on_condition_error is not None:
            try:
                on_condition_error(e)
            except Exception:
                pass
        return False


def _update_watchdog_armed_state(
    *,
    rule: WatchdogRule,
    state: RuleState,
    env: Json,
    unknown: bool,
    on_condition_error: Callable[[BaseException], None] | None = None,
) -> None:
    if rule.arm is None:
        return
    if rule.arm.disarm_condition is not None and _evaluate_watchdog_condition(
        rule.arm.disarm_condition,
        env,
        unknown=unknown,
        on_condition_error=on_condition_error,
    ):
        state.armed = False
    if _evaluate_watchdog_condition(
        rule.arm.condition,
        env,
        unknown=unknown,
        on_condition_error=on_condition_error,
    ):
        state.armed = True


def _watchdog_stable_ready(*, rule: WatchdogRule, state: RuleState, now_mono: float) -> bool:
    if rule.stable_for_s <= 0:
        return True
    if state.stable_since_mono is None:
        state.stable_since_mono = now_mono
    return (now_mono - state.stable_since_mono) >= rule.stable_for_s


def _watchdog_cooldown_ready(*, rule: WatchdogRule, state: RuleState, now_mono: float) -> bool:
    if state.last_trigger_mono is None:
        return True
    return (now_mono - state.last_trigger_mono) >= rule.cooldown_s


def _reset_watchdog_confirmation(state: RuleState) -> None:
    if state.confirmation is None:
        return
    for progress in state.confirmation.values():
        progress["count"] = 0
        progress["evidence"] = []


def _watchdog_confirmation_ready(
    *, rule: WatchdogRule, state: RuleState, snapshot: Json, alarm: bool, env: Json
) -> bool:
    confirmation = rule.confirmation
    if confirmation is None:
        return True
    if state.confirmation is None:
        state.confirmation = {
            alias: {"count": 0, "last_t_mono_recv": None, "evidence": []}
            for alias in confirmation.sample_aliases
        }
    if not alarm:
        _reset_watchdog_confirmation(state)
        return False
    ready = False
    for alias in confirmation.sample_aliases:
        progress = state.confirmation[alias]
        entry = snapshot.get(alias, {})
        marker = entry.get("t_mono_recv")
        # A valid timestamp is the identity of a manager-received sample.
        # Cached samples (same timestamp) deliberately do not advance.
        if not entry.get("ok") or marker is None:
            progress["count"] = 0
            progress["evidence"] = []
            progress["last_t_mono_recv"] = marker
            continue
        if marker == progress.get("last_t_mono_recv"):
            ready = ready or int(progress["count"]) >= confirmation.consecutive_samples
            continue
        progress["last_t_mono_recv"] = marker
        branch_alarm: bool = alarm
        if alias in confirmation.branch_conditions:
            branch_alarm = _evaluate_watchdog_condition(
                confirmation.branch_conditions[alias], env, unknown=False
            )
        if not branch_alarm:
            progress["count"] = 0
            progress["evidence"] = []
            continue
        progress["count"] = int(progress["count"]) + 1
        evidence = list(progress["evidence"])
        evidence.append(
            {"t_mono_recv": marker, "value": entry.get("value"), "quality": entry.get("quality")}
        )
        progress["evidence"] = evidence[-confirmation.consecutive_samples :]
        ready = ready or int(progress["count"]) >= confirmation.consecutive_samples
    return ready


def _watchdog_confirmation_alarm(
    *, rule: WatchdogRule, env: Json, alarm: bool
) -> bool:
    """Evaluate each multi-source branch independently of other bindings."""
    confirmation = rule.confirmation
    if confirmation is None or not confirmation.branch_conditions:
        return alarm
    return alarm and any(
        _evaluate_watchdog_condition(condition, env, unknown=False)
        for condition in confirmation.branch_conditions.values()
    )


def _watchdog_confirmation_gate(
    *,
    rule: WatchdogRule,
    state: RuleState,
    snapshot: Json,
    alarm: bool,
    unknown: bool,
    env: Json,
) -> bool:
    """Apply confirmation without weakening fail-safe unknown triggers."""
    if unknown and rule.on_unknown == "trigger":
        _reset_watchdog_confirmation(state)
        return True
    return _watchdog_confirmation_ready(
        rule=rule, state=state, snapshot=snapshot, alarm=alarm, env=env
    )


def evaluate_watchdog_rule(
    *,
    rule: WatchdogRule,
    state: RuleState,
    telemetry_getter: Callable[[str, str], dict[str, Any] | None],
    now_mono: float,
    on_condition_error: Callable[[BaseException], None] | None = None,
) -> tuple[bool, bool, bool, Json]:
    """Evaluate one watchdog rule against current telemetry.

    Returns the 4-tuple `(triggered, alarm, unknown, snapshot)`. Callers
    that see `triggered=True` are responsible for executing the rule's
    actions AND for marking the rule's cooldown via
    `mark_watchdog_triggered(state, now_mono)`. Pre-this-fix the
    cooldown was marked here, before the caller had a chance to act —
    a caller that never executed actions still incurred the cooldown,
    and a failed action chain still locked the rule out for
    `cooldown_s`. Splitting the assignment lets the caller decide when
    to "commit" the cooldown (e.g. at the moment of action submission).

    `on_condition_error`, when supplied, is invoked with any exception
    raised by `eval_condition(rule.condition, env)` or by the arming /
    disarming condition. Default `None` preserves the previous silent-
    failure behaviour for backwards compatibility with callers that
    destructure the 4-tuple but don't care about diagnostics.
    """
    env, snapshot, unknown = _resolve_watchdog_bindings(
        rule, telemetry_getter=telemetry_getter, now_mono=now_mono
    )
    _update_watchdog_armed_state(
        rule=rule,
        state=state,
        env=env,
        unknown=unknown,
        on_condition_error=on_condition_error,
    )
    alarm, condition_evaluation = _evaluate_watchdog_alarm(
        rule=rule,
        env=env,
        unknown=unknown,
        on_condition_error=on_condition_error,
    )
    # ``on_unknown: trigger`` is already the fail-safe decision. Branch
    # conditions and valid-sample confirmation cannot be evaluated while a
    # required input is unavailable, and must not suppress that decision.
    if not unknown:
        alarm = _watchdog_confirmation_alarm(rule=rule, env=env, alarm=alarm)
    state.last_evaluated_mono = now_mono
    state.alarm = alarm
    state.unknown = unknown
    state.snapshot = snapshot
    state.condition_evaluation = condition_evaluation

    if rule.arm is not None and not state.armed:
        state.stable_since_mono = None
        _reset_watchdog_confirmation(state)
        return False, alarm, unknown, snapshot

    if not alarm:
        state.stable_since_mono = None
        _watchdog_confirmation_ready(
            rule=rule, state=state, snapshot=snapshot, alarm=alarm, env=env
        )
        return False, alarm, unknown, snapshot

    if rule.latch and state.latched:
        return False, alarm, unknown, snapshot

    confirmation_ready = _watchdog_confirmation_gate(
        rule=rule,
        state=state,
        snapshot=snapshot,
        alarm=alarm,
        unknown=unknown,
        env=env,
    )
    if not _watchdog_stable_ready(rule=rule, state=state, now_mono=now_mono):
        return False, alarm, unknown, snapshot

    if not confirmation_ready:
        return False, alarm, unknown, snapshot

    if not _watchdog_cooldown_ready(rule=rule, state=state, now_mono=now_mono):
        return False, alarm, unknown, snapshot

    # NOTE: `state.last_trigger_mono` is intentionally NOT set here.
    # The caller marks the cooldown via `mark_watchdog_triggered()`
    # once it has decided to act on the triggered=True signal (and
    # WatchdogProcess does so at the moment it submits the action
    # chain to its worker thread). This avoids a missed cooldown when
    # the caller never executes actions and avoids leaving a failed
    # action chain locked out for `cooldown_s`.
    if rule.latch:
        state.latched = True
    if rule.arm is not None and rule.arm.disarm_on_trigger:
        state.armed = False
    return True, alarm, unknown, snapshot


def mark_watchdog_triggered(state: RuleState, now_mono: float) -> None:
    """Mark a rule as triggered at `now_mono` so the cooldown gate is
    armed. Callers that act on `evaluate_watchdog_rule`'s `triggered=True`
    must call this after committing to the action chain; otherwise the
    cooldown would never engage and the rule would re-trigger every
    tick.
    """
    state.last_trigger_mono = now_mono


def _confirmation_status(rule: WatchdogRule, state: RuleState) -> Json | None:
    confirmation = rule.confirmation
    if confirmation is None:
        return None
    progress = state.confirmation or {}
    return {
        "consecutive_samples": confirmation.consecutive_samples,
        "sample_aliases": list(confirmation.sample_aliases),
        "any": [
            {"sample_alias": alias, "condition": condition}
            for alias, condition in confirmation.branch_conditions.items()
        ]
        or None,
        "progress": {
            alias: {
                "count": int(progress.get(alias, {}).get("count", 0)),
                "evidence": list(progress.get(alias, {}).get("evidence", [])),
            }
            for alias in confirmation.sample_aliases
        },
    }


class WatchdogProcess(ManagedProcessBase):
    _state_file: str | None = None
    _saved_state: Json | None = None

    def __init__(
        self,
        *,
        manager_rpc: str,
        manager_pub: str,
        process_id: str,
        rpc_timeout_ms: int,
        heartbeat_endpoint: str | None,
        heartbeat_period_s: float,
        tick_s: float,
        rulesets: list[WatchdogRuleset] | None = None,
        rules: str | Path | list[str | Path] | None = None,
        rules_dir: str | Path | None = None,
    ) -> None:
        rulesets = _normalize_rulesets_arg(
            rulesets=rulesets, rules=rules, rules_dir=rules_dir
        )
        super().__init__(
            process_id=process_id,
            heartbeat_endpoint=heartbeat_endpoint,
            heartbeat_period_s=heartbeat_period_s,
        )
        self._manager_helper = ManagerClientHelper(
            manager_rpc=manager_rpc,
            manager_pub=manager_pub,
            rpc_timeout_ms=int(rpc_timeout_ms),
        )
        self._tick_s = max(0.05, float(tick_s))

        self._watchdog_entries: dict[str, WatchdogEntry] = {}
        self._ruleset_order: list[str] = []
        for ruleset in rulesets:
            if ruleset.watchdog_id in self._watchdog_entries:
                raise ValueError(f"Duplicate watchdog_id {ruleset.watchdog_id!r}")
            self._watchdog_entries[ruleset.watchdog_id] = WatchdogEntry(
                ruleset=ruleset, enabled=ruleset.enabled
            )
            self._ruleset_order.append(ruleset.watchdog_id)

        self._states: dict[tuple[str, str], RuleState] = {}
        for ruleset in rulesets:
            for rule in ruleset.rules:
                self._states[(ruleset.watchdog_id, rule.name)] = RuleState()

        self._state_file = os.environ.get(PROCESS_STATE_FILE_ENV) or None
        restored = self._restore_runtime_state()

        self._init_rpc_router()
        self._manager = self._manager_helper.init_client(
            ctx=self._ctx,
            process_id=self._process_id,
            subscribe_telemetry=True,
        )
        self._init_poller()

        # Actions are dispatched off the main tick onto a single worker
        # so a slow / failed remediation can't wedge the watchdog loop
        # (heartbeat keeps publishing RUNNING while actions hang
        # otherwise). max_workers=1 keeps ManagerClient.call safely
        # single-threaded (its DEALER socket isn't thread-safe).
        self._action_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"watchdog-actions-{self._process_id}"
        )
        # Set per rule when its action chain is submitted (worker
        # thread) so the cooldown gate covers the in-flight attempt and
        # any subsequent ones get a chance after the cooldown clears.
        # Pre-fix this was set inside evaluate_watchdog_rule before the
        # action ran, which meant a NO-OP caller (or a caller that never
        # called _execute_actions) still incurred the cooldown.
        self._inflight_action_keys: set[tuple[str, str]] = set()
        self._inflight_lock = threading.Lock()
        # Rate-limit state for rule-condition error events. A misconfigured
        # rule that raises every tick would otherwise flood
        # manager.watchdog.rule_error; cap at one event per
        # `_rule_error_period_s` seconds per (watchdog_id, rule_name).
        self._rule_error_last_mono: dict[tuple[str, str], float] = {}
        self._rule_error_period_s: float = 30.0

        self._advertise_process_rpc()
        self._start_heartbeat_thread(state_provider=lambda: "RUNNING")
        self._publish_rules_loaded()
        if restored:
            self._publish_event(
                "manager.watchdog.state_restored",
                {"process_id": self._process_id, "rulesets": restored},
            )
        self._rpc_registry = self._build_rpc_registry()

    # -- state kept across a process restart ----------------------------
    #
    # Without this, a restart would re-enable a ruleset that another process
    # had suspended on purpose, and would forget that a rule was armed.

    def _runtime_state(self) -> Json:
        rulesets: Json = {}
        for watchdog_id, entry in self._watchdog_entries.items():
            states = {r.name: self._states[(watchdog_id, r.name)] for r in entry.ruleset.rules}
            rulesets[watchdog_id] = {
                "enabled": entry.enabled,
                "default_enabled": entry.ruleset.enabled,
                "armed": [name for name, state in states.items() if state.armed],
                "latched": [name for name, state in states.items() if state.latched],
            }
        return {"version": 1, "rulesets": rulesets}

    def _save_runtime_state(self) -> None:
        if self._state_file is None:
            return
        state = self._runtime_state()
        if state == self._saved_state:
            return
        tmp = f"{self._state_file}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f)
            os.replace(tmp, self._state_file)
        except OSError as exc:
            # Protection goes on; only a restart would lose the state. Not
            # marked as saved, so the next tick tries again.
            print(f"[watchdog] could not save state: {exc}", file=sys.stderr, flush=True)
            return
        self._saved_state = state

    def _restore_runtime_state(self) -> Json:
        """Apply the state a previous run of this process saved, if any."""
        if self._state_file is None:
            return {}
        try:
            with open(self._state_file, encoding="utf-8") as f:
                saved = json.load(f)
            rulesets = {k: dict(v) for k, v in saved["rulesets"].items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"[watchdog] could not read saved state: {exc}", file=sys.stderr, flush=True)
            return {}
        restored: Json = {}
        for watchdog_id, item in rulesets.items():
            entry = self._watchdog_entries.get(watchdog_id)
            if entry is not None:
                restored[watchdog_id] = self._restore_ruleset(entry, item)
        return restored

    def _restore_ruleset(self, entry: WatchdogEntry, item: Json) -> Json:
        # An edited default in the rules file wins over the older runtime state.
        if item.get("default_enabled") == entry.ruleset.enabled:
            entry.enabled = bool(item.get("enabled", entry.enabled))
        armed = set(item.get("armed") or ())
        latched = set(item.get("latched") or ())
        for rule in entry.ruleset.rules:
            state = self._states[(entry.ruleset.watchdog_id, rule.name)]
            state.armed = rule.arm is not None and rule.name in armed
            state.latched = rule.latch and rule.name in latched
        return {"enabled": entry.enabled, "armed": sorted(armed), "latched": sorted(latched)}

    def _publish_event(self, topic: str, payload: Json) -> None:
        self._manager_helper.publish_event(self._require_manager(), topic=topic, payload=payload)

    def _publish_rules_loaded(self) -> None:
        rules: list[Json] = []
        watchdog_ids: list[str] = []
        for watchdog_id in self._ruleset_order:
            ruleset = self._watchdog_entries[watchdog_id].ruleset
            watchdog_ids.append(watchdog_id)
            for rule in ruleset.rules:
                rules.append(
                    {
                        "watchdog_id": watchdog_id,
                        "rule": rule.name,
                        "severity": rule.severity,
                    }
                )
        payload = {
            "process_id": self._process_id,
            "watchdog_ids": watchdog_ids,
            "rules": rules,
        }
        self._publish_event("manager.watchdog.rules_loaded", payload)

    def _publish_triggered(
        self,
        *,
        watchdog_id: str,
        rule: WatchdogRule,
        unknown: bool,
        snapshot: Json,
        state: RuleState,
        trip_id: str,
    ) -> None:
        payload = {
            "process_id": self._process_id,
            "trip_id": trip_id,
            "watchdog_id": watchdog_id,
            "rule": rule.name,
            "severity": rule.severity,
            "message": rule.message
            or f"Watchdog {watchdog_id}:{rule.name} triggered",
            "alarm": True,
            "unknown": unknown,
            "snapshot": snapshot,
            "timing": {
                "stable_for_s": rule.stable_for_s,
                "cooldown_s": rule.cooldown_s,
                "latched": rule.latch,
                "armed": state.armed,
            },
            "confirmation": _confirmation_status(rule, state),
        }
        self._publish_event("manager.watchdog.triggered", payload)

    def _publish_latched(
        self,
        *,
        watchdog_id: str,
        rule: WatchdogRule,
        state: RuleState,
        trip_id: str,
    ) -> None:
        self._publish_event(
            "manager.watchdog.latched",
            {
                "process_id": self._process_id,
                "trip_id": trip_id,
                "watchdog_id": watchdog_id,
                "rule": rule.name,
                "severity": rule.severity,
                "alarm": state.alarm,
                "unknown": state.unknown,
            },
        )

    def _publish_recovered(
        self,
        *,
        watchdog_id: str,
        rule: WatchdogRule,
        state: RuleState,
        trip_id: str,
    ) -> None:
        self._publish_event(
            "manager.watchdog.recovered",
            {
                "process_id": self._process_id,
                "trip_id": trip_id,
                "watchdog_id": watchdog_id,
                "rule": rule.name,
                "alarm": False,
                "unknown": state.unknown,
                "latched": state.latched,
                "snapshot": state.snapshot,
                "condition_evaluation": state.condition_evaluation,
            },
        )

    def _publish_action_event(
        self,
        topic: str,
        *,
        trip_id: str,
        watchdog_id: str,
        rule: WatchdogRule,
        command: Json,
        action_index: int,
        action_count: int,
        attempt: int,
        max_attempts: int,
        duration_ms: float | None = None,
        error: Any = None,
    ) -> None:
        payload: Json = {
            "process_id": self._process_id,
            "trip_id": trip_id,
            "watchdog_id": watchdog_id,
            "rule": rule.name,
            "command": command,
            "action_index": action_index,
            "action_count": action_count,
            "attempt": attempt,
            "max_attempts": max_attempts,
        }
        if duration_ms is not None:
            payload["duration_ms"] = round(max(0.0, duration_ms), 3)
        if error is not None:
            payload["error"] = error
        self._publish_event(topic, payload)

        # Backwards-compatible bus alias. Keep this unpromoted by the
        # manager log formatter so legacy subscribers continue to work
        # without duplicating the new action lifecycle in persisted logs.
        if topic == "manager.watchdog.action_started":
            self._publish_event(
                "manager.watchdog.action_sent",
                {
                    "process_id": self._process_id,
                    "watchdog_id": watchdog_id,
                    "rule": rule.name,
                    "command": command,
                    "attempt": attempt,
                    "retries": max_attempts - 1,
                },
            )

    def _execute_actions(
        self, *, watchdog_id: str, rule: WatchdogRule, trip_id: str | None = None
    ) -> Json:
        trip_id = trip_id or uuid.uuid4().hex
        chain_started_mono = time.monotonic()
        action_results: list[Json] = []
        action_count = len(rule.actions)
        for action_index, action in enumerate(rule.actions):
            total_attempts = 1 + max(0, int(action.retries))
            # Build the manager request + an event descriptor per action kind.
            # Device commands go straight to the router as a `command`; process
            # actions are wrapped in a `manager.processes.rpc` envelope (same
            # shape used by the client/gateway, e.g. sequencer.pause).
            if isinstance(action, ProcessAction):
                params = _with_trip_context(
                    action, watchdog_id=watchdog_id, rule=rule, trip_id=trip_id
                )
                command_payload = {
                    "process_id": action.process_id,
                    "action": action.action,
                    "params": params,
                }
                req = {
                    "type": "manager.processes.rpc",
                    "process_id": action.process_id,
                    "request": {"type": action.action, "params": params},
                    "caller_process_id": self._process_id,
                }
            else:
                command_payload = {
                    "device_id": action.device_id,
                    "action": action.action,
                    "params": action.params,
                }
                req = {
                    "type": "command",
                    "device_id": action.device_id,
                    "action": action.action,
                    "params": action.params,
                    "caller_process_id": self._process_id,
                }
            for attempt in range(1, total_attempts + 1):
                self._publish_action_event(
                    "manager.watchdog.action_started",
                    trip_id=trip_id,
                    watchdog_id=watchdog_id,
                    rule=rule,
                    command=command_payload,
                    action_index=action_index,
                    action_count=action_count,
                    attempt=attempt,
                    max_attempts=total_attempts,
                )
                timeout_ms = None
                if action.timeout_s is not None:
                    timeout_ms = max(1, int(float(action.timeout_s) * 1000))
                attempt_started_mono = time.monotonic()
                call_error: str | None = None
                try:
                    resp = self._require_manager().call(req, timeout_ms=timeout_ms)
                except Exception as exc:
                    # A transport/client exception from one target must be handled
                    # like a failed attempt, not abort the remaining safety actions.
                    resp = None
                    call_error = repr(exc)
                duration_ms = (time.monotonic() - attempt_started_mono) * 1000.0
                if call_error is None and resp is not None and _resp_ok(resp):
                    self._publish_action_event(
                        "manager.watchdog.action_succeeded",
                        trip_id=trip_id,
                        watchdog_id=watchdog_id,
                        rule=rule,
                        command=command_payload,
                        action_index=action_index,
                        action_count=action_count,
                        attempt=attempt,
                        max_attempts=total_attempts,
                        duration_ms=duration_ms,
                    )
                    action_results.append(
                        {
                            "action_index": action_index,
                            "command": command_payload,
                            "ok": True,
                            "attempts": attempt,
                        }
                    )
                    break
                error = (
                    call_error
                    if call_error is not None
                    else (resp if resp is not None else "timeout")
                )
                final_attempt = attempt == total_attempts
                self._publish_action_event(
                    (
                        "manager.watchdog.action_failed"
                        if final_attempt
                        else "manager.watchdog.action_retry"
                    ),
                    trip_id=trip_id,
                    watchdog_id=watchdog_id,
                    rule=rule,
                    command=command_payload,
                    action_index=action_index,
                    action_count=action_count,
                    attempt=attempt,
                    max_attempts=total_attempts,
                    duration_ms=duration_ms,
                    error=error,
                )
                if final_attempt:
                    action_results.append(
                        {
                            "action_index": action_index,
                            "command": command_payload,
                            "ok": False,
                            "attempts": attempt,
                            "error": error,
                        }
                    )

        failed_actions = sum(1 for result in action_results if not result["ok"])
        summary = {
            "process_id": self._process_id,
            "trip_id": trip_id,
            "watchdog_id": watchdog_id,
            "rule": rule.name,
            "success": failed_actions == 0,
            "action_count": action_count,
            "succeeded_actions": action_count - failed_actions,
            "failed_actions": failed_actions,
            "duration_ms": round(
                max(0.0, (time.monotonic() - chain_started_mono) * 1000.0), 3
            ),
            "actions": action_results,
        }
        self._publish_event("manager.watchdog.action_chain_completed", summary)
        return summary

    def _evaluate_rules(self) -> None:
        now_mono = time.monotonic()
        for watchdog_id in self._ruleset_order:
            entry = self._watchdog_entries[watchdog_id]
            if not entry.enabled:
                continue
            ruleset = entry.ruleset
            for rule in ruleset.rules:
                state = self._states[(watchdog_id, rule.name)]
                key = (watchdog_id, rule.name)
                previous_latched = state.latched
                triggered, _alarm, unknown, snapshot = evaluate_watchdog_rule(
                    rule=rule,
                    state=state,
                    telemetry_getter=self._require_manager().get_latest,
                    now_mono=now_mono,
                    on_condition_error=self._make_condition_error_callback(
                        watchdog_id=watchdog_id, rule_name=rule.name
                    ),
                )
                if (
                    state.active_trip_id is not None
                    and not state.active_trip_recovered
                    and state.alarm is False
                    and state.unknown is False
                    and not (
                        isinstance(state.condition_evaluation, dict)
                        and state.condition_evaluation.get("error") is not None
                    )
                ):
                    recovered_trip_id = state.active_trip_id
                    self._publish_recovered(
                        watchdog_id=watchdog_id,
                        rule=rule,
                        state=state,
                        trip_id=recovered_trip_id,
                    )
                    state.active_trip_recovered = True
                    if not state.latched:
                        state.active_trip_id = None
                if not triggered:
                    continue
                # If a previous action chain for this same rule is still
                # in flight on the worker, skip submitting another one.
                # This shouldn't normally happen because we set the
                # cooldown at submit time, but guards against the
                # narrow window between submit and the cooldown actually
                # being observed by the next tick.
                with self._inflight_lock:
                    if key in self._inflight_action_keys:
                        continue
                    self._inflight_action_keys.add(key)
                # Mark the cooldown at SUBMIT time so the next tick
                # doesn't re-trigger before the worker has run. This
                # used to happen inside evaluate_watchdog_rule, which
                # incurred the cooldown even for callers that never
                # executed actions (and for action chains that were
                # never given a chance to run, e.g. mid-shutdown).
                mark_watchdog_triggered(state, now_mono)
                trip_id = uuid.uuid4().hex
                state.active_trip_id = trip_id
                state.active_trip_recovered = False
                self._publish_triggered(
                    watchdog_id=watchdog_id,
                    rule=rule,
                    unknown=unknown,
                    snapshot=snapshot,
                    state=state,
                    trip_id=trip_id,
                )
                if not previous_latched and state.latched:
                    self._publish_latched(
                        watchdog_id=watchdog_id,
                        rule=rule,
                        state=state,
                        trip_id=trip_id,
                    )
                self._submit_actions(
                    watchdog_id=watchdog_id,
                    rule=rule,
                    key=key,
                    trip_id=trip_id,
                )
                # Keep the completed evidence through the trigger event, then
                # require a new three-sample streak before any future trip.
                _reset_watchdog_confirmation(state)

    def _submit_actions(
        self,
        *,
        watchdog_id: str,
        rule: WatchdogRule,
        key: tuple[str, str],
        trip_id: str,
    ) -> None:
        state = self._states[key]
        state.last_action_chain = {
            "trip_id": trip_id,
            "state": "running",
            "success": None,
            "action_count": len(rule.actions),
            "succeeded_actions": 0,
            "failed_actions": 0,
            "actions": [],
        }
        try:
            future = self._action_executor.submit(
                self._execute_actions,
                watchdog_id=watchdog_id,
                rule=rule,
                trip_id=trip_id,
            )
        except RuntimeError:
            # Executor was shut down (e.g. during graceful stop). Persist the
            # failed submission so status does not misleadingly retain an older
            # successful action chain.
            state.last_action_chain = {
                "trip_id": trip_id,
                "state": "error",
                "success": False,
                "action_count": len(rule.actions),
                "succeeded_actions": 0,
                "failed_actions": len(rule.actions),
                "actions": [],
                "error": "action executor is unavailable",
            }
            # Drop the in-flight marker so a future tick can re-trigger cleanly
            # if the watchdog comes back online.
            with self._inflight_lock:
                self._inflight_action_keys.discard(key)
            self._publish_event(
                "manager.watchdog.action_chain_error",
                {
                    "process_id": self._process_id,
                    "trip_id": trip_id,
                    "watchdog_id": watchdog_id,
                    "rule": rule.name,
                    "error": "action executor is unavailable",
                },
            )
            return

        def on_done(done_future: Future[Json]) -> None:
            self._on_action_chain_done(done_future, key, trip_id)

        future.add_done_callback(on_done)

    def _on_action_chain_done(
        self, future: Future[Json], key: tuple[str, str], trip_id: str
    ) -> None:
        # Keep the rule marked in-flight until its result has been persisted.
        # Otherwise a new trip can be submitted in the tiny window between
        # removing the marker and recording the previous completion, allowing
        # the older callback to overwrite the new chain's "running" state.
        state = self._states.get(key)
        try:
            summary = future.result()
            if (
                state is not None
                and isinstance(state.last_action_chain, dict)
                and state.last_action_chain.get("trip_id") == trip_id
            ):
                state.last_action_chain = {**summary, "state": "completed"}
        except Exception as exc:
            if (
                state is not None
                and isinstance(state.last_action_chain, dict)
                and state.last_action_chain.get("trip_id") == trip_id
            ):
                previous = state.last_action_chain
                state.last_action_chain = {
                    **previous,
                    "state": "error",
                    "success": False,
                    "failed_actions": int(previous.get("action_count", 0)),
                    "error": repr(exc),
                }
            try:
                self._publish_event(
                    "manager.watchdog.action_chain_error",
                    {
                        "process_id": self._process_id,
                        "trip_id": trip_id,
                        "watchdog_id": key[0],
                        "rule": key[1],
                        "error": repr(exc),
                    },
                )
            except Exception:
                pass
        finally:
            with self._inflight_lock:
                self._inflight_action_keys.discard(key)

    def _make_condition_error_callback(
        self, *, watchdog_id: str, rule_name: str
    ) -> Callable[[BaseException], None]:
        """Build a per-(watchdog_id, rule_name) callback that publishes
        a rate-limited rule_error event when the rule's condition
        expression raises. Before this fix, `_evaluate_watchdog_alarm`
        and `_evaluate_watchdog_condition` swallowed all exceptions
        silently — a misconfigured rule (typo in field name,
        divide-by-zero, etc.) appeared as "never triggers" forever.
        """
        rate_key = (watchdog_id, rule_name)

        def _callback(exc: BaseException) -> None:
            now = time.monotonic()
            last = self._rule_error_last_mono.get(rate_key)
            if last is not None and (now - last) < self._rule_error_period_s:
                return
            self._rule_error_last_mono[rate_key] = now
            try:
                self._publish_event(
                    "manager.watchdog.rule_error",
                    {
                        "process_id": self._process_id,
                        "watchdog_id": watchdog_id,
                        "rule": rule_name,
                        "error": repr(exc),
                    },
                )
            except Exception:
                pass

        return _callback

    def _clear_rule_state(
        self, watchdog_id: str, rule_name: str, *, request_id: Any = None
    ) -> Json:
        state = self._states.get((watchdog_id, rule_name))
        if state is None:
            return {"ok": False, "error": "rule not found"}
        prev_latched = bool(state.latched)
        prev_armed = bool(state.armed)
        trip_id = state.active_trip_id
        state.latched = False
        state.armed = False
        state.stable_since_mono = None
        _reset_watchdog_confirmation(state)
        if prev_latched:
            state.active_trip_id = None
            state.active_trip_recovered = False
            payload = {
                "process_id": self._process_id,
                "trip_id": trip_id,
                "watchdog_id": watchdog_id,
                "rule": rule_name,
                "previous_latched": prev_latched,
                "previous_armed": prev_armed,
                "alarm": state.alarm,
                "unknown": state.unknown,
            }
            if request_id is not None:
                payload["request_id"] = request_id
            self._publish_event("manager.watchdog.latch_cleared", payload)
        # Preserve the original public event contract for existing bus
        # subscribers. This alias intentionally retains its old payload and
        # is not promoted into manager logs, avoiding duplicate JSONL lines.
        self._publish_event(
            "manager.watchdog.cleared",
            {
                "process_id": self._process_id,
                "watchdog_id": watchdog_id,
                "rule": rule_name,
                "previous_latched": prev_latched,
                "previous_armed": prev_armed,
            },
        )
        return {
            "ok": True,
            "changed": prev_latched,
            "previous_latched": prev_latched,
            "previous_armed": prev_armed,
        }

    def _watchdog_capability_members(self) -> list[MemberSpec]:
        members: list[MemberSpec] = [
            method("watchdog.status", params=None, doc="Get watchdog status."),
            method(
                "watchdog.clear_latch",
                params=[
                    param("watchdog_id", required=False, default=None, annotation="str"),
                    param("rule", required=False, default=None, annotation="str"),
                    param("all", required=False, default=False, annotation="bool"),
                ],
                doc="Clear latch for a rule or all rules.",
            ),
            method(
                "watchdog.enable",
                params=[
                    param("watchdog_id", required=True, default=None, annotation="str"),
                ],
                doc="Enable a watchdog ruleset.",
            ),
            method(
                "watchdog.disable",
                params=[
                    param("watchdog_id", required=True, default=None, annotation="str"),
                ],
                doc="Disable a watchdog ruleset.",
            ),
            method("watchdog.enable_all", params=None, doc="Enable all watchdogs."),
            method("watchdog.disable_all", params=None, doc="Disable all watchdogs."),
        ]
        return self._with_common_capabilities(members)

    def _rpc_watchdog_capabilities(self, req: Json) -> Json:
        return {
            "request_id": req.get("request_id"),
            "ok": True,
            "result": capabilities_payload(self._watchdog_capability_members()),
        }

    def _rpc_watchdog_status(self, req: Json) -> Json:
        watchdogs: list[Json] = []
        now_mono = time.monotonic()
        for watchdog_id in self._ruleset_order:
            entry = self._watchdog_entries[watchdog_id]
            ruleset = entry.ruleset
            rules_out: list[Json] = []
            for rule in ruleset.rules:
                state = self._states[(watchdog_id, rule.name)]
                rules_out.append(
                    {
                        "name": rule.name,
                        "severity": rule.severity,
                        "message": rule.message,
                        "condition": rule.condition,
                        "arm": None if rule.arm is None else {
                            "condition": rule.arm.condition,
                            "disarm_condition": rule.arm.disarm_condition,
                            "disarm_on_trigger": rule.arm.disarm_on_trigger,
                        },
                        "confirmation": _confirmation_status(rule, state),
                        "telemetry": [
                            {
                                "as": binding.alias,
                                "device_id": binding.device_id,
                                "signal": binding.signal,
                                "max_age_s": binding.max_age_s,
                                "required": binding.required,
                            }
                            for binding in rule.telemetry
                        ],
                        "actions": [
                            _action_status_payload(action)
                            for action in rule.actions
                        ],
                        "stable_for_s": rule.stable_for_s,
                        "cooldown_s": rule.cooldown_s,
                        "latch": rule.latch,
                        "on_unknown": rule.on_unknown,
                        "latched": state.latched,
                        "armed": state.armed,
                        "alarm": state.alarm,
                        "unknown": state.unknown,
                        "snapshot": state.snapshot,
                        "condition_evaluation": state.condition_evaluation,
                        "last_evaluated_mono": state.last_evaluated_mono,
                        "last_evaluated_age_s": None
                        if state.last_evaluated_mono is None
                        else max(0.0, now_mono - state.last_evaluated_mono),
                        "stable_since_mono": state.stable_since_mono,
                        "stable_since_age_s": None
                        if state.stable_since_mono is None
                        else max(0.0, now_mono - state.stable_since_mono),
                        "last_trigger_mono": state.last_trigger_mono,
                        "last_trigger_age_s": None
                        if state.last_trigger_mono is None
                        else max(0.0, now_mono - state.last_trigger_mono),
                        "active_trip_id": state.active_trip_id,
                        "last_action_chain": state.last_action_chain,
                    }
                )
            watchdogs.append(
                {
                    "watchdog_id": watchdog_id,
                    "enabled": entry.enabled,
                    "rules": rules_out,
                }
            )
        return {
            "request_id": req.get("request_id"),
            "ok": True,
            "result": {"watchdogs": watchdogs},
        }

    def _rpc_watchdog_enable_disable(self, req: Json, *, enable: bool) -> Json:
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return {
                "request_id": req.get("request_id"),
                "ok": False,
                "error": {"code": "invalid_params"},
            }
        watchdog_id = params.get("watchdog_id")
        if not watchdog_id:
            return {
                "request_id": req.get("request_id"),
                "ok": False,
                "error": {"code": "missing_watchdog_id"},
            }
        watchdog_id_text = str(watchdog_id)
        entry = self._watchdog_entries.get(watchdog_id_text)
        if entry is None:
            return {
                "request_id": req.get("request_id"),
                "ok": False,
                "error": {"code": "unknown_watchdog"},
            }
        entry.enabled = enable
        self._save_runtime_state()
        return {
            "request_id": req.get("request_id"),
            "ok": True,
            "result": {"watchdog_id": watchdog_id_text, "enabled": entry.enabled},
        }

    def _rpc_watchdog_enable(self, req: Json) -> Json:
        return self._rpc_watchdog_enable_disable(req, enable=True)

    def _rpc_watchdog_disable(self, req: Json) -> Json:
        return self._rpc_watchdog_enable_disable(req, enable=False)

    def _rpc_watchdog_enable_all_disable_all(self, req: Json, *, enable: bool) -> Json:
        for entry in self._watchdog_entries.values():
            entry.enabled = enable
        self._save_runtime_state()
        return {
            "request_id": req.get("request_id"),
            "ok": True,
            "result": {"enabled": enable, "count": len(self._watchdog_entries)},
        }

    def _rpc_watchdog_enable_all(self, req: Json) -> Json:
        return self._rpc_watchdog_enable_all_disable_all(req, enable=True)

    def _rpc_watchdog_disable_all(self, req: Json) -> Json:
        return self._rpc_watchdog_enable_all_disable_all(req, enable=False)

    def _rpc_watchdog_clear_all_latches(self, req_id: Any) -> Json:
        cleared: list[Json] = []
        for watchdog_id in self._ruleset_order:
            ruleset = self._watchdog_entries[watchdog_id].ruleset
            for rule in ruleset.rules:
                result = self._clear_rule_state(
                    watchdog_id, rule.name, request_id=req_id
                )
                if result.get("ok"):
                    cleared.append(
                        {
                            "watchdog_id": watchdog_id,
                            "rule": rule.name,
                            "previous_latched": result.get("previous_latched"),
                            "previous_armed": result.get("previous_armed"),
                            "changed": result.get("changed"),
                        }
                    )
        return {"request_id": req_id, "ok": True, "result": {"cleared": cleared}}

    def _rpc_watchdog_clear_scoped(
        self, req_id: Any, *, watchdog_id: str, rule_name: str
    ) -> Json:
        if watchdog_id not in self._watchdog_entries:
            return {
                "request_id": req_id,
                "ok": False,
                "error": {"code": "unknown_watchdog"},
            }
        result = self._clear_rule_state(
            watchdog_id, rule_name, request_id=req_id
        )
        if not result.get("ok"):
            return {
                "request_id": req_id,
                "ok": False,
                "error": {"code": "unknown_rule"},
            }
        return {
            "request_id": req_id,
            "ok": True,
            "result": {
                "watchdog_id": watchdog_id,
                "rule": rule_name,
                "previous_latched": result.get("previous_latched"),
                "previous_armed": result.get("previous_armed"),
                "changed": result.get("changed"),
            },
        }

    def _find_watchdog_rule_matches(self, *, rule_name: str) -> list[tuple[str, str]]:
        matches: list[tuple[str, str]] = []
        for watchdog_id in self._ruleset_order:
            for rule in self._watchdog_entries[watchdog_id].ruleset.rules:
                if rule.name == rule_name:
                    matches.append((watchdog_id, rule.name))
        return matches

    def _rpc_watchdog_clear_unscoped(self, req_id: Any, *, rule_name: str) -> Json:
        matches = self._find_watchdog_rule_matches(rule_name=rule_name)
        if not matches:
            return {
                "request_id": req_id,
                "ok": False,
                "error": {"code": "unknown_rule"},
            }
        if len(matches) > 1:
            return {
                "request_id": req_id,
                "ok": False,
                "error": {
                    "code": "ambiguous_rule",
                    "matches": [{"watchdog_id": m[0], "rule": m[1]} for m in matches],
                },
            }
        w_id, r_name = matches[0]
        result = self._clear_rule_state(w_id, r_name, request_id=req_id)
        return {
            "request_id": req_id,
            "ok": True,
            "result": {
                "watchdog_id": w_id,
                "rule": r_name,
                "previous_latched": result.get("previous_latched"),
                "previous_armed": result.get("previous_armed"),
                "changed": result.get("changed"),
            },
        }

    def _rpc_watchdog_clear_latch(self, req: Json) -> Json:
        req_id = req.get("request_id")
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return {
                "request_id": req_id,
                "ok": False,
                "error": {"code": "invalid_params"},
            }
        if params.get("all"):
            return self._rpc_watchdog_clear_all_latches(req_id)

        watchdog_id = params.get("watchdog_id")
        rule_name = params.get("rule")
        if not rule_name:
            return {
                "request_id": req_id,
                "ok": False,
                "error": {"code": "missing_rule"},
            }
        rule_name_text = str(rule_name)
        if watchdog_id is not None:
            return self._rpc_watchdog_clear_scoped(
                req_id, watchdog_id=str(watchdog_id), rule_name=rule_name_text
            )
        return self._rpc_watchdog_clear_unscoped(req_id, rule_name=rule_name_text)

    def _build_rpc_registry(self) -> RpcDispatchRegistry:
        handlers = {
            "process.capabilities": self._rpc_watchdog_capabilities,
            "watchdog.status": self._rpc_watchdog_status,
            "watchdog.enable": self._rpc_watchdog_enable,
            "watchdog.disable": self._rpc_watchdog_disable,
            "watchdog.enable_all": self._rpc_watchdog_enable_all,
            "watchdog.disable_all": self._rpc_watchdog_disable_all,
            "watchdog.clear_latch": self._rpc_watchdog_clear_latch,
        }
        return RpcDispatchRegistry(
            handlers=handlers,
            aliases={"watchdog.get_status": "watchdog.status"},
        )

    def _handle_rpc(self, req: Json) -> Json:
        common = self._handle_common_rpc(req)
        if common is not None:
            return common
        params = req.get("params", {}) or {}
        if not isinstance(params, dict):
            return self.rpc_invalid_params(req)
        if not hasattr(self, "_rpc_registry"):
            self._rpc_registry = self._build_rpc_registry()
        dispatched = self._rpc_registry.dispatch_with_canonical(req)
        if dispatched is not None:
            return dispatched
        return self.rpc_unknown(req)

    def close(self) -> None:
        # Stop accepting new action chains AND wait for any in-flight
        # chain to finish so we don't tear down the ManagerClient out
        # from under it. The chain is bounded by per-action timeout x
        # retries x action-count, so the wait is bounded; in practice
        # actions are sub-second.
        try:
            self._action_executor.shutdown(wait=True, cancel_futures=False)
        except Exception:
            pass
        super().close()

    def run(self) -> None:
        try:
            next_tick = time.monotonic() + self._tick_s
            while True:
                now = time.monotonic()
                timeout_s = max(0.0, next_tick - now)
                timeout_ms = int(min(timeout_s, 0.5) * 1000)
                self._set_phase("poll", f"timeout_ms={timeout_ms}")
                self._poll_and_drain(timeout_ms)

                now = time.monotonic()
                if now >= next_tick:
                    self._set_phase("evaluate_rules")
                    self._evaluate_rules()
                    self._save_runtime_state()
                    self._mark_progress("rules evaluated")
                    next_tick = now + self._tick_s
                else:
                    self._set_phase("idle")
                    self._mark_progress()
        finally:
            self.close()


def main(argv: list[str] | None = None) -> None:
    ns = _parse_args(argv)
    try:
        proc = WatchdogProcess(
            manager_rpc=ns.manager_rpc,
            manager_pub=ns.manager_pub,
            process_id=ns.process_id,
            rpc_timeout_ms=ns.rpc_timeout_ms,
            heartbeat_endpoint=ns.heartbeat_endpoint,
            heartbeat_period_s=ns.heartbeat_period_s,
            tick_s=ns.tick_s,
            rules=list(ns.rules) if ns.rules else None,
            rules_dir=ns.rules_dir,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    proc.run()


if __name__ == "__main__":
    main()
