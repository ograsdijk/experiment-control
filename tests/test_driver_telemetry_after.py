# ruff: noqa: E402
"""`telemetry_after`: publish a readback soon after listed commands."""

import json
import sys
import threading
import time
import unittest
from pathlib import Path

import zmq

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from experiment_control._manager.config import device_spec_from_yaml
from experiment_control._manager.process_supervision import build_driver_cmd
from experiment_control.driver import DeviceRunner
from experiment_control.types import TelemetryCall, TelemetryOut
from tests._temp_utils import repo_temp_dir

_DRIVER_CODE = """
class Synth:
    def __init__(self) -> None:
        self.freq = 1.0
        self.power = 0.0

    def connect(self) -> None:
        return

    def disconnect(self) -> None:
        return

    def set_frequency(self, freq_hz: float) -> None:
        self.freq = float(freq_hz)

    def set_power(self, dbm: float) -> None:
        self.power = float(dbm)

    def get_frequency(self) -> float:
        return self.freq

    def get_power(self) -> float:
        return self.power
"""

# Long enough that no periodic read falls inside a test.
_PERIOD_S = 30.0


class TelemetryAfterTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = repo_temp_dir("driver-telemetry-after")
        self.base = Path(temp.__enter__())
        self.addCleanup(temp.__exit__, None, None, None)
        self.driver_path = self.base / "synth.py"
        self.driver_path.write_text(_DRIVER_CODE, encoding="utf-8")

    def _runner(self, telemetry_after: list[str], registry: str) -> DeviceRunner:
        def call(method: str, signal: str) -> TelemetryCall:
            return TelemetryCall(
                method=method, outputs=[TelemetryOut(signal=signal, kind="scalar")]
            )

        return DeviceRunner(
            device_id="synth",
            device_class_path=str(self.driver_path),
            device_class_name="Synth",
            device_init_kwargs={},
            registry_endpoint=registry,
            telemetry_calls=[call("get_frequency", "freq"), call("get_power", "power")],
            telemetry_period_s=_PERIOD_S,
            telemetry_after=telemetry_after,
        )

    def _start(self, telemetry_after: list[str]) -> None:
        """Run a connected driver and drop its first periodic telemetry."""
        ctx = zmq.Context()
        self.addCleanup(ctx.destroy, 0)
        registry = ctx.socket(zmq.REP)
        port = registry.bind_to_random_port("tcp://127.0.0.1")
        runner = self._runner(telemetry_after, f"tcp://127.0.0.1:{port}")
        thread = threading.Thread(target=runner.run, daemon=True)
        thread.start()

        def stop() -> None:
            runner._stop = True  # noqa: SLF001
            thread.join(timeout=5.0)

        self.addCleanup(stop)
        self.assertTrue(registry.poll(5000), "driver did not register")
        endpoints = registry.recv_json()
        registry.send_json({"ok": True, "status": "OK"})
        self.sub = ctx.socket(zmq.SUB)
        self.sub.setsockopt(zmq.SUBSCRIBE, b"synth/telemetry")
        self.sub.connect(endpoints["pub_endpoint"])
        self.rpc = ctx.socket(zmq.REQ)
        self.rpc.connect(endpoints["rpc_endpoint"])
        self._call("connect_device")
        while self.sub.poll(300):
            self.sub.recv_multipart()

    def _call(self, action: str, **params: float) -> None:
        self.rpc.send_json({"id": 1, "action": action, "params": params})
        self.assertTrue(self.rpc.poll(5000), f"no reply to {action}")
        self.assertEqual(self.rpc.recv_json()["status"], "OK")

    def _next_values(self, timeout_ms: int) -> dict[str, float] | None:
        if not self.sub.poll(timeout_ms):
            return None
        payload = json.loads(self.sub.recv_multipart()[1])
        return {name: item["value"] for name, item in payload["signals"].items()}

    def test_listed_command_publishes_its_readback_once(self) -> None:
        self._start(["set_frequency"])
        start = time.monotonic()
        self._call("set_frequency", freq_hz=5.0)
        values = self._next_values(2000)
        self.assertIsNotNone(values)
        assert values is not None
        self.assertEqual(values["freq"], 5.0)
        self.assertLess(time.monotonic() - start, 1.0)
        # Afterwards the normal (here 30 s) period applies again.
        self.assertIsNone(self._next_values(400))

    def test_command_sent_directly_after_goes_before_the_read(self) -> None:
        self._start(["set_frequency"])
        self._call("set_frequency", freq_hz=5.0)
        self._call("set_power", dbm=-3.0)
        self.assertEqual(self._next_values(2000), {"freq": 5.0, "power": -3.0})

    def test_other_commands_do_not_publish(self) -> None:
        self._start(["set_frequency"])
        self._call("set_power", dbm=-3.0)
        self.assertIsNone(self._next_values(400))

    def test_repeated_commands_cannot_postpone_the_read(self) -> None:
        self._start(["set_frequency"])
        deadline = time.monotonic() + 1.0
        values = None
        while values is None and time.monotonic() < deadline:
            self._call("set_frequency", freq_hz=5.0)
            values = self._next_values(0)
        self.assertIsNotNone(values)

    def test_unknown_action_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "set_freq"):
            self._runner(["set_freq"], "tcp://127.0.0.1:5555")

    def _spec(self, extra: str):  # noqa: ANN202
        path = self.base / "device.yaml"
        path.write_text(
            "device_id: synth\n"
            f"driver: {{file: '{self.driver_path.as_posix()}', class_name: Synth}}\n"
            f"telemetry_calls: []\n{extra}",
            encoding="utf-8",
        )
        return device_spec_from_yaml(path)

    def test_yaml_setting_reaches_the_driver_command_line(self) -> None:
        self.assertEqual(self._spec("").telemetry_after, [])
        spec = self._spec("telemetry_after: [set_frequency]\n")

        class _Manager:
            _registry_bind = "tcp://127.0.0.1:5555"
            _instance_id = "test"

        cmd = build_driver_cmd(_Manager(), spec)
        value = cmd[cmd.index("--telemetry-after-json") + 1]
        self.assertEqual(json.loads(value), ["set_frequency"])

    def test_yaml_setting_must_be_a_list_of_names(self) -> None:
        for bad in ("set_frequency", "[1]", "['']"):
            with self.subTest(bad=bad), self.assertRaisesRegex(TypeError, "telemetry_after"):
                self._spec(f"telemetry_after: {bad}\n")


if __name__ == "__main__":
    unittest.main()
