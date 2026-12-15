"""A restarted DeviceRouter gets back what it only learns at runtime.

The router learns driver/process endpoints from manager events and interceptor
routes from registrations. A router the manager restarts used to start with
none of them: local device commands failed with ``driver_not_running`` and no
command interceptor (frequency step guard, interlocks) ran. Now the manager
stores the routes and the router loads endpoints, states and routes from
``manager.router.state`` before it opens its public port.
"""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from typing import Any

from experiment_control._manager.route_handlers import (
    command_interceptor_routes_snapshot,
    register_command_interceptor_routes,
    route_command_interceptor_register,
    route_command_interceptor_unregister,
    route_router_state,
    unregister_command_interceptor_routes,
)
from experiment_control.processes.device_router import (
    CommandInterceptorRoute,
    DeviceRouter,
)


def _make_manager() -> SimpleNamespace:
    """Manager with the real interceptor store and the real route handlers."""
    manager = SimpleNamespace(
        _command_interceptor_routes=[],
        _command_interceptor_order=0,
        _command_interceptor_cache={},
        _command_interceptor_cache_max=2048,
        _events=[],
        _devices={
            "freq1": SimpleNamespace(
                driver_process_state="RUNNING", rpc_endpoint="tcp://127.0.0.1:5001"
            ),
            "dead": SimpleNamespace(
                driver_process_state="FAILED", rpc_endpoint="tcp://127.0.0.1:5002"
            ),
        },
        _processes={
            "guard": SimpleNamespace(state="RUNNING", rpc_endpoint="tcp://127.0.0.1:5101"),
            "interlock": SimpleNamespace(state="STOPPED", rpc_endpoint=None),
        },
    )
    manager._publish_manager_event = lambda topic, payload: manager._events.append(
        (topic, payload)
    )
    manager._command_interceptor_routes_snapshot = (
        lambda: command_interceptor_routes_snapshot(manager)
    )
    manager._register_command_interceptor_routes = (
        lambda process_id, routes_raw, *, replace: register_command_interceptor_routes(
            manager,
            process_id,
            routes_raw,
            replace=replace,
            route_cls=CommandInterceptorRoute,
        )
    )
    manager._unregister_command_interceptor_routes = (
        lambda process_id: unregister_command_interceptor_routes(manager, process_id)
    )
    return manager


class _ManagerClient:
    """Stands in for the router's ManagerClient, answering with real handlers."""

    def __init__(self, manager: SimpleNamespace, *, fail_first: int = 0) -> None:
        self.manager = manager
        self.calls: list[dict[str, Any]] = []
        self.fail_first = fail_first

    def call(self, payload: dict[str, Any], *, timeout_ms: int) -> Any:
        del timeout_ms
        self.calls.append(payload)
        if self.fail_first > 0:
            self.fail_first -= 1
            return None
        rtype = payload["type"]
        if rtype == "manager.router.state":
            resp = route_router_state(self.manager, payload)
        elif rtype == "manager.interceptors.register":
            resp = route_command_interceptor_register(self.manager, payload)
        elif rtype == "manager.interceptors.unregister":
            resp = route_command_interceptor_unregister(self.manager, payload)
        else:
            raise AssertionError(f"unexpected request {rtype}")
        # Like ManagerClient: the reply carries the id of the router's own call.
        return {**resp, "request_id": "router-call-id"}


def _make_router(client: _ManagerClient | None) -> DeviceRouter:
    router = DeviceRouter.__new__(DeviceRouter)
    router._manager = client  # type: ignore[assignment]
    router._device_rpc_timeout_ms = 1500
    router._device_endpoints = {}
    router._device_states = {}
    router._process_endpoints = {}
    router._process_states = {}
    router._route_lock = threading.Lock()
    router._routes = []
    router._route_cache = {}
    router._route_order = 0
    return router


def _register(router: DeviceRouter, process_id: str, routes: list[dict], *, replace: bool = True) -> dict:
    return router._handle_command_interceptor(
        {
            "type": "manager.interceptors.register",
            "process_id": process_id,
            "routes": routes,
            "replace": replace,
        }
    )


def _route_keys(router: DeviceRouter) -> list[tuple[str, str, str, int]]:
    return [(r.process_id, r.device_id, r.action, r.order) for r in router._routes]


class ManagerRouterStateTests(unittest.TestCase):
    def test_snapshot_gives_endpoints_only_for_running_drivers(self) -> None:
        manager = _make_manager()
        resp = route_router_state(manager, {"type": "manager.router.state"})
        self.assertTrue(resp["ok"])
        devices = {d["device_id"]: d for d in resp["result"]["devices"]}
        self.assertEqual(devices["freq1"]["rpc_endpoint"], "tcp://127.0.0.1:5001")
        self.assertEqual(devices["freq1"]["state"], "RUNNING")
        self.assertIsNone(devices["dead"]["rpc_endpoint"])
        self.assertEqual(devices["dead"]["state"], "FAILED")
        processes = {p["process_id"]: p for p in resp["result"]["processes"]}
        self.assertEqual(processes["guard"]["rpc_endpoint"], "tcp://127.0.0.1:5101")
        self.assertEqual(processes["interlock"]["state"], "STOPPED")
        self.assertEqual(resp["result"]["interceptor_routes"], [])


class RouterRestoreTests(unittest.TestCase):
    def test_restarted_router_gets_back_endpoints_and_routes(self) -> None:
        manager = _make_manager()
        first = _make_router(_ManagerClient(manager))
        resp = _register(first, "guard", [{"device_id": "freq1", "action": "set_frequency"}])
        self.assertTrue(resp["ok"], resp)

        restarted = _make_router(_ManagerClient(manager))
        restarted._load_manager_state()

        self.assertEqual(restarted._device_endpoints, {"freq1": "tcp://127.0.0.1:5001"})
        self.assertEqual(restarted._device_states, {"freq1": "RUNNING", "dead": "FAILED"})
        self.assertEqual(restarted._process_endpoints, {"guard": "tcp://127.0.0.1:5101"})
        self.assertEqual(restarted._process_states["interlock"], "STOPPED")
        self.assertEqual(_route_keys(restarted), _route_keys(first))
        self.assertEqual(
            [r.process_id for r in restarted._command_interceptor_chain("freq1", "set_frequency")],
            ["guard"],
        )

    def test_load_retries_then_fails_rather_than_start_without_routes(self) -> None:
        manager = _make_manager()
        router = _make_router(_ManagerClient(manager, fail_first=2))
        router._load_manager_state(attempts=3)
        self.assertIn("freq1", router._device_endpoints)

        router = _make_router(_ManagerClient(manager, fail_first=3))
        with self.assertRaises(RuntimeError):
            router._load_manager_state(attempts=3)

    def test_registration_is_stored_by_the_manager_with_its_order(self) -> None:
        manager = _make_manager()
        client = _ManagerClient(manager)
        router = _make_router(client)
        _register(router, "guard", [{"device_id": "freq1", "action": "set_frequency"}])
        _register(router, "interlock", [{"device_id": "*", "action": "set_frequency"}])

        self.assertEqual(
            [c["type"] for c in client.calls], ["manager.interceptors.register"] * 2
        )
        self.assertEqual(
            _route_keys(router),
            [
                (r["process_id"], r["device_id"], r["action"], r["order"])
                for r in manager._command_interceptor_routes_snapshot()
            ],
        )
        # The router no longer publishes route events itself; the manager does.
        self.assertEqual(
            [t for t, _ in manager._events],
            ["manager.command_interceptor.routes_updated"] * 2,
        )

    def test_manager_event_for_a_registration_already_applied_changes_nothing(self) -> None:
        manager = _make_manager()
        router = _make_router(_ManagerClient(manager))
        _register(router, "guard", [{"device_id": "freq1", "action": "set_frequency"}])
        _register(router, "guard", [{"device_id": "freq1", "action": "get"}], replace=False)
        before = _route_keys(router)
        for topic, payload in manager._events:
            router._handle_manager_topic(topic, payload)
        self.assertEqual(_route_keys(router), before)

    def test_reply_does_not_carry_the_routers_own_request_id(self) -> None:
        # The router echoes the caller's request_id onto the reply; a reply
        # that already has the router-to-manager id would keep that one and
        # the caller's ManagerClient would discard it as stale (the
        # interceptor process then fails to start: "no response").
        router = _make_router(_ManagerClient(_make_manager()))
        for req in (
            {
                "type": "manager.interceptors.register",
                "process_id": "guard",
                "routes": [{"device_id": "freq1", "action": "x"}],
                "replace": True,
                "request_id": "caller-id",
            },
            {
                "type": "manager.interceptors.unregister",
                "process_id": "guard",
                "request_id": "caller-id",
            },
        ):
            with self.subTest(req=req["type"]):
                resp = router._handle_command_interceptor(req)
                self.assertTrue(resp["ok"], resp)
                self.assertNotIn("request_id", resp)

    def test_refused_registration_leaves_routes_unchanged(self) -> None:
        manager = _make_manager()
        router = _make_router(_ManagerClient(manager))
        resp = _register(router, "unknown_proc", [{"device_id": "freq1", "action": "x"}])
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "register_failed")
        self.assertEqual(router._routes, [])

    def test_registration_without_a_manager_answer_fails(self) -> None:
        router = _make_router(_ManagerClient(_make_manager(), fail_first=1))
        resp = _register(router, "guard", [{"device_id": "freq1", "action": "x"}])
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "register_failed")
        self.assertEqual(router._routes, [])

    def test_routes_the_manager_drops_are_dropped_by_the_router(self) -> None:
        # e.g. manager.processes.remove drops the process's routes in the
        # manager, which announces routes_updated with no routes.
        manager = _make_manager()
        router = _make_router(_ManagerClient(manager))
        _register(router, "guard", [{"device_id": "freq1", "action": "set_frequency"}])
        _register(router, "interlock", [{"device_id": "freq1", "action": "set_frequency"}])
        router._handle_manager_topic(
            "manager.command_interceptor.routes_updated",
            {"process_id": "guard", "routes": [], "replace": True},
        )
        self.assertEqual([r.process_id for r in router._routes], ["interlock"])
        router._handle_manager_topic(
            "manager.command_interceptor.routes_unregistered",
            {"process_id": "interlock", "removed": True, "routes": []},
        )
        self.assertEqual(router._routes, [])

    def test_malformed_route_event_is_ignored(self) -> None:
        router = _make_router(None)
        router._handle_manager_topic(
            "manager.command_interceptor.routes_updated",
            {"process_id": "guard", "routes": "nope", "replace": True},
        )
        self.assertEqual(router._routes, [])

    def test_unregister_goes_through_the_manager(self) -> None:
        manager = _make_manager()
        router = _make_router(_ManagerClient(manager))
        _register(router, "guard", [{"device_id": "freq1", "action": "set_frequency"}])
        resp = router._handle_command_interceptor(
            {"type": "manager.interceptors.unregister", "process_id": "guard"}
        )
        self.assertTrue(resp["ok"])
        self.assertEqual(router._routes, [])
        self.assertEqual(manager._command_interceptor_routes_snapshot(), [])


if __name__ == "__main__":
    unittest.main()
