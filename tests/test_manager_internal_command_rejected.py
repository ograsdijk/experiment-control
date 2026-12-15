"""F14: the manager's internal RPC port refuses device commands.

Device commands run in the DeviceRouter (public RPC port), on a worker per
device. The manager used to run a ``command`` that reached its internal port on
its main loop, holding up every other manager request for the device RPC
timeout. It now answers with an error that names the router port, without
touching the driver.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from experiment_control._manager.device_routing import route_device_request


def _manager(**extra: object) -> SimpleNamespace:
    return SimpleNamespace(
        _devices={"freq1": SimpleNamespace(rpc_endpoint="tcp://127.0.0.1:7001")},
        _call_device_rpc=mock.Mock(side_effect=AssertionError("driver must not be called")),
        _apply_command_interceptors=mock.Mock(side_effect=AssertionError("no interceptors")),
        **extra,
    )


class InternalCommandRejectedTests(unittest.TestCase):
    def test_command_is_refused_with_the_router_endpoint(self) -> None:
        manager = _manager(_external_rpc_bind="tcp://0.0.0.0:7000")
        resp = route_device_request(
            manager,
            "command",
            {"type": "command", "device_id": "freq1", "action": "set_frequency", "params": {}},
        )
        assert resp is not None
        self.assertIs(resp["ok"], False)
        self.assertEqual(resp["error"]["code"], "command_wrong_endpoint")
        self.assertIn("tcp://0.0.0.0:7000", resp["error"]["message"])
        self.assertEqual(
            resp["error"]["details"],
            {
                "device_id": "freq1",
                "action": "set_frequency",
                "router_rpc_bind": "tcp://0.0.0.0:7000",
            },
        )
        manager._call_device_rpc.assert_not_called()
        manager._apply_command_interceptors.assert_not_called()

    def test_capabilities_and_unknown_devices_are_refused_too(self) -> None:
        manager = _manager(_external_rpc_bind="tcp://127.0.0.1:6000")
        for req in (
            {"type": "command", "device_id": "freq1", "action": "capabilities"},
            {"type": "command", "device_id": "nope", "action": "get"},
        ):
            with self.subTest(req=req):
                resp = route_device_request(manager, "command", req)
                assert resp is not None
                self.assertEqual(resp["error"]["code"], "command_wrong_endpoint")
        manager._call_device_rpc.assert_not_called()

    def test_message_without_a_known_router_endpoint(self) -> None:
        resp = route_device_request(
            _manager(), "command", {"type": "command", "device_id": "freq1", "action": "x"}
        )
        assert resp is not None
        self.assertEqual(resp["error"]["code"], "command_wrong_endpoint")
        self.assertIsNone(resp["error"]["details"]["router_rpc_bind"])

    def test_other_device_requests_still_route(self) -> None:
        manager = _manager()
        manager._list_devices_status_snapshot = mock.Mock(return_value=[{"device_id": "freq1"}])
        resp = route_device_request(manager, "device.list_status", {"type": "device.list_status"})
        self.assertEqual(resp, {"ok": True, "result": [{"device_id": "freq1"}]})


if __name__ == "__main__":
    unittest.main()
