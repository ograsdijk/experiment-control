"""Interlock and watchdog behaviour when their own process dies, hangs or restarts."""

from __future__ import annotations

import os
import tempfile
import textwrap
import unittest
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from experiment_control._manager import interceptor_routes
from experiment_control._manager.models import CommandInterceptorRoute
from experiment_control._manager.process_supervision import (
    maybe_restart_managed_process,
    maybe_schedule_restart,
    process_state_file,
    stop_process_handle,
    update_managed_process_exit_state,
)
from experiment_control.processes.device_router import DeviceRouter
from experiment_control.processes.interlock import InterlockProcess, RulesetEntry, _parse_ruleset
from experiment_control.processes.watchdog import (
    RuleState,
    WatchdogEntry,
    WatchdogProcess,
)
from experiment_control.processes.watchdog import _parse_ruleset as parse_watchdog_ruleset
from experiment_control.utils.command_interceptors import apply_command_interceptor_chain
from experiment_control.validation.config import validate_instance_config

OFF = {"device_id": "ps", "action": "set_output", "params": {"enabled": False}}


def _interlock_rules(**extra: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "interceptor_id": "i",
        "rules": [
            {"name": "r", "match": {"device_id": "ps", "action": "set_output"}, "condition": {"always": False}},
            {"name": "other", "match": {"device_id": "ps", "action": "set_v"}, "condition": {"always": True}},
        ],
        **extra,
    }


class AllowWhenUnavailableTests(unittest.TestCase):
    def _route(self) -> Any:
        """The route as the router holds it, through every hop from the rules file."""
        interlock = object.__new__(InterlockProcess)
        entry = RulesetEntry(
            ruleset=_parse_ruleset(_interlock_rules(allow_when_unavailable=[OFF]), source="t"), enabled=True
        )
        interlock._ruleset_entries = {"i": entry}
        interlock._ruleset_order = ["i"]
        interlock._rule_enabled = {}
        routes = interlock._routes_for_enabled_rules()
        self.assertNotIn("allow_when_unavailable", routes[1])

        manager = SimpleNamespace(
            _command_interceptor_routes=[],
            _command_interceptor_cache=OrderedDict(),
            _command_interceptor_order=0,
            _command_interceptor_cache_max=64,
        )
        added = interceptor_routes.register(
            manager, process_id="il", routes_raw=routes, replace=True, route_cls=CommandInterceptorRoute
        )
        snapshot = interceptor_routes.snapshot(manager)
        self.assertEqual(added, snapshot)
        return DeviceRouter._parse_route_payloads(snapshot)[0]

    def _send(self, params: dict[str, Any], *, status: str = "timeout", up: bool = True, resp: Any = None):
        events: list[dict[str, Any]] = []
        ok, _cmd, err = apply_command_interceptor_chain(
            initial_command={"device_id": "ps", "action": "set_output", "params": params},
            chain=[self._route()],
            request_id=1,
            caller_process_id=None,
            is_route_available=lambda _pid: up,
            call_interceptor=lambda _pid, _req: (status, resp, None),
            publish_event=lambda _topic, payload: events.append(payload),
        )
        self.assertEqual(ok, err is None)
        return ok, events

    def test_off_passes_when_the_interlock_is_dead_or_silent(self) -> None:
        for kwargs in ({"up": False}, {"status": "timeout"}, {"status": "ok", "resp": "junk"}):
            ok, events = self._send({"enabled": False}, **kwargs)
            self.assertTrue(ok, kwargs)
            self.assertTrue(events[0]["error"]["allowed_without_check"])

    def test_everything_else_stays_blocked(self) -> None:
        for params in ({"enabled": True}, {"enabled": 0}, {"enabled": "false"}, {"enabled": None}, {}):
            ok, events = self._send(params)
            self.assertFalse(ok, params)
            self.assertNotIn("allowed_without_check", events[0]["error"])

    def test_a_running_interlock_still_decides(self) -> None:
        ok, _events = self._send({"enabled": False}, status="ok", resp={"ok": True, "allow": False})
        self.assertFalse(ok)

    def test_params_are_required_and_wildcards_rejected(self) -> None:
        for bad in ({"device_id": "ps", "action": "set_output"}, {**OFF, "action": "*"}, {**OFF, "device_id": "*"}):
            with self.assertRaises(ValueError):
                _parse_ruleset(_interlock_rules(allow_when_unavailable=[bad]), source="t")


class _Popen:
    def __init__(self) -> None:
        self.rc: int | None = None
        self.killed = 0

    def poll(self) -> int | None:
        return self.rc

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        self.killed += 1


class HungProcessRestartTests(unittest.TestCase):
    def _hung(self, policy: str = "ON_FAILURE") -> tuple[Any, Any, list[str]]:
        started: list[str] = []
        handle = SimpleNamespace(
            spec=SimpleNamespace(
                process_id="wd", restart_policy=policy, restart_backoff_s=0.0, max_restarts=None, shutdown_timeout_s=3.0
            ),
            state="FAILED", popen=_Popen(), popen_pid=1, pid=1, rpc_endpoint=None, last_exit_code=None,
            last_error="heartbeat stale", last_error_kind="heartbeat_stale", stop_requested_t_mono=100.0,
            next_restart_t_mono=None, kill_attempts=0, heartbeat_kill_pending=True, restart_count=0,
        )
        manager = SimpleNamespace(
            _publish_process_event=lambda *_a: None,
            _close_process_rpc=lambda _h: None,
            _maybe_recover_process_start_collision=lambda _h: False,
            _try_restart_process=lambda h: started.append(h.spec.process_id),
        )
        manager._maybe_schedule_restart = lambda h, now: maybe_schedule_restart(manager, h, now)
        return manager, handle, started

    def test_restarts_after_the_hung_process_is_gone(self) -> None:
        for rc in (1, 0, -15):
            manager, handle, started = self._hung()
            maybe_restart_managed_process(manager, handle, 101.0)
            self.assertEqual((started, handle.popen.killed), ([], 0))
            update_managed_process_exit_state(manager, handle, rc)
            self.assertEqual(handle.state, "FAILED")
            maybe_restart_managed_process(manager, handle, 101.1)
            self.assertEqual(started, ["wd"])

    def test_kills_a_process_that_ignores_terminate(self) -> None:
        manager, handle, started = self._hung()
        maybe_restart_managed_process(manager, handle, 104.0)
        self.assertEqual((started, handle.popen.killed), ([], 1))

    def test_never_policy_and_operator_stop_do_not_restart(self) -> None:
        manager, handle, started = self._hung("NEVER")
        update_managed_process_exit_state(manager, handle, 1)
        maybe_restart_managed_process(manager, handle, 101.0)
        self.assertEqual(started, [])

        manager, handle, started = self._hung()
        maybe_restart_managed_process(manager, handle, 101.0)  # restart scheduled
        stop_process_handle(manager, handle)
        update_managed_process_exit_state(manager, handle, 1)
        for now in (102.0, 110.0):
            maybe_restart_managed_process(manager, handle, now)
        self.assertEqual(started, [])

    def test_operator_stop_of_a_process_that_just_crashed(self) -> None:
        manager, handle, started = self._hung()
        handle.heartbeat_kill_pending = False
        handle.stop_requested_t_mono = None
        handle.state = "RUNNING"
        handle.popen.rc = 1  # died, and the supervisor has not seen it yet
        stop_process_handle(manager, handle)
        for now in (102.0, 110.0):
            maybe_restart_managed_process(manager, handle, now)
        self.assertEqual(started, [])


class DuplicateSignalValidationTests(unittest.TestCase):
    def test_repeated_signal_is_an_error(self) -> None:
        call = "  - {method: m, outputs: [{signal: s, kind: scalar, dtype: int64}]}\n"
        head = "version: 1\ndevice_id: d\ndriver: {module: x, class_name: Y}\ntelemetry_calls:\n"
        for count, expected in ((1, []), (2, ["duplicate telemetry signal 's'"])):
            with tempfile.TemporaryDirectory() as tmp:
                devices = Path(tmp) / "devices"
                devices.mkdir()
                (devices / "d.yaml").write_text(head + call * count, encoding="utf-8")
                messages = [d.message for d in validate_instance_config(Path(tmp))]
            self.assertEqual([m for m in messages if "duplicate" in m], expected)


def _watchdog(enabled: bool = True) -> WatchdogProcess:
    rules = [
        {
            "name": name,
            "latch": True,
            "arm": {"condition": {"always": False}},
            "inputs": {"telemetry": [{"as": "p", "device": "g", "signal": "p"}]},
            "condition": {"gt": ["${p.value}", 1]},
            "actions": [{"command": {"device_id": "ps", "action": "off", "params": {}}}],
        }
        for name in ("a", "b")
    ]
    ruleset = parse_watchdog_ruleset(
        {"version": 1, "watchdog_id": "w", "enabled": enabled, "rules": rules}, source="t"
    )
    proc = object.__new__(WatchdogProcess)
    proc._watchdog_entries = {"w": WatchdogEntry(ruleset=ruleset, enabled=ruleset.enabled)}
    proc._ruleset_order = ["w"]
    proc._states = {("w", "a"): RuleState(), ("w", "b"): RuleState()}
    return proc


class WatchdogStateAcrossRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = os.path.join(tmp, "wd.json")

    def _restarted(self, **kwargs: Any) -> WatchdogProcess:
        proc = _watchdog(**kwargs)
        proc._state_file = self.path
        proc._restore_runtime_state()
        return proc

    def test_suspended_ruleset_stays_suspended_and_armed_rule_armed(self) -> None:
        first = self._restarted()
        resp = first._rpc_watchdog_disable({"params": {"watchdog_id": "w"}})
        self.assertTrue(resp["ok"])
        first._states[("w", "a")].armed = True
        first._states[("w", "b")].latched = True
        first._save_runtime_state()

        second = self._restarted()
        self.assertFalse(second._watchdog_entries["w"].enabled)
        self.assertEqual([second._states[("w", n)].armed for n in "ab"], [True, False])
        self.assertEqual([second._states[("w", n)].latched for n in "ab"], [False, True])

    def test_disable_is_saved_before_it_is_answered(self) -> None:
        self._restarted()._rpc_watchdog_disable_all({})
        self.assertFalse(self._restarted()._watchdog_entries["w"].enabled)

    def test_changed_default_wins(self) -> None:
        self._restarted()._rpc_watchdog_disable_all({})
        self._restarted(enabled=False)._rpc_watchdog_enable_all({})
        self.assertTrue(self._restarted()._watchdog_entries["w"].enabled)

    def test_broken_or_unwritable_file_keeps_the_rules_running(self) -> None:
        Path(self.path).write_text("{", encoding="utf-8")
        proc = self._restarted()
        self.assertTrue(proc._watchdog_entries["w"].enabled)
        proc._state_file = os.path.join(self.path, "no", "dir.json")
        proc._save_runtime_state()
        self.assertIsNone(proc._saved_state)

    def test_state_file_belongs_to_one_manager_run(self) -> None:
        one, two = SimpleNamespace(), SimpleNamespace()
        self.assertEqual(process_state_file(one, "w/d"), process_state_file(one, "w/d"))
        self.assertNotEqual(process_state_file(one, "wd"), process_state_file(two, "wd"))
        with mock.patch("tempfile.mkdtemp", side_effect=OSError):
            self.assertIsNone(process_state_file(SimpleNamespace(), "wd"))


class InterlockMatchValidationTests(unittest.TestCase):
    def _messages(self, stack: str, *, extra: str = "") -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "rules").mkdir()
            (root / "rules" / "interlock.yaml").write_text(
                textwrap.dedent(
                    """
                    version: 1
                    interceptor_id: i
                    rules:
                      - {name: local, match: {device_id: hv, action: on}, condition: {always: true}}
                      - {name: dead, match: {device_id: gauge, action: ig_on}, condition: {always: true}}
                    """
                )
                + extra,
                encoding="utf-8",
            )
            (root / "stack.yaml").write_text(stack, encoding="utf-8")
            return [f"{d.severity} {d.field_path}" for d in validate_instance_config(root)]

    def test_rule_on_a_mirrored_device_is_an_error(self) -> None:
        stack = (
            "federation: {enabled: %s, peers: [{peer_id: p, "
            "mirror_devices: [{local_id: gauge, remote_device_id: g}]}]}\n"
        )
        self.assertEqual(self._messages(stack % "true"), ["error rules[1].match.device_id"])
        self.assertEqual(self._messages(stack % "false"), [])
        self.assertEqual(self._messages("{}\n"), [])

    def test_partial_pattern_is_an_error(self) -> None:
        rule = "  - {name: r, match: {device_id: %s, action: %s}, condition: {always: true}}\n"
        for device, action, field in (
            ('"psu_*"', "on", "device_id"),
            ("hv", '"set_*"', "action"),
        ):
            self.assertEqual(
                self._messages("{}\n", extra=rule % (device, action)),
                [f"error rules[2].match.{field}"],
            )
        self.assertEqual(self._messages("{}\n", extra=rule % ('"*"', '"*"')), [])


if __name__ == "__main__":
    unittest.main()
