import queue
import shutil
import sys
import tempfile
import threading
import time
import uuid
import json
from collections import deque
from contextlib import contextmanager
from pathlib import Path
import unittest

import h5py
import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from unittest.mock import patch  # noqa: E402

import experiment_control.processes.hdf_writer as hdf_writer_module  # noqa: E402
from experiment_control.processes.hdf_writer import (  # noqa: E402
    HdfWriter,
    _BG_SENTINEL,
    _CaptureSequencerYamlRequest,
    _FlushBatch,
    _RecordRunInProgressRequest,
    _convert_value,
    _create_device_dataset,
    _dtype_for,
    _ingest_process_schema,
    _ingest_schema,
)
from experiment_control.processes.hdf_writer_dtypes import (  # noqa: E402
    DEFAULT_STR_LEN,
    str_length_for,
    stream_chunk_frames,
)
from experiment_control.shm.shm_ring import ShmRingWriter  # noqa: E402


def test_hdf_frame_metadata_dtype_rejects_reserved_or_incompatible_fields() -> None:
    invalid = (
        np.dtype([("seq", "uint64")]),
        np.dtype([("path/name", "float64")]),
        np.dtype([("label", "U8")]),
    )
    for dtype in invalid:
        with np.testing.assert_raises(ValueError):
            hdf_writer_module._validated_frame_metadata_dtype(dtype)  # noqa: SLF001


def _drop_run_in_progress_checks(writer: HdfWriter) -> None:
    """Remove the check every file open queues, for tests that read the queue."""
    kept = []
    while True:
        try:
            item = writer._bg_queue.get_nowait()  # noqa: SLF001
        except queue.Empty:
            break
        if not isinstance(item, _RecordRunInProgressRequest):
            kept.append(item)
    for item in kept:
        writer._bg_queue.put_nowait(item)  # noqa: SLF001


def _as_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


@contextmanager
def _temp_dir() -> object:
    root = ROOT / ".tmp_tests"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"tmp_{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


tempfile.TemporaryDirectory = _temp_dir  # type: ignore[assignment]


class HdfWriterEventModeTests(unittest.TestCase):
    def _make_writer(
        self, *, event_log_mode: str, measurement_schema_path: str | None = None
    ) -> HdfWriter:
        return HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            measurement_schema_path=measurement_schema_path,
            event_log_mode=event_log_mode,  # type: ignore[arg-type]
        )

    def test_should_keep_event_all(self) -> None:
        writer = self._make_writer(event_log_mode="all")
        self.assertTrue(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.command",
                msg={"ok": True},
            )
        )
        self.assertTrue(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.log",
                msg={"severity": "info"},
            )
        )

    def test_should_keep_event_failures_only(self) -> None:
        writer = self._make_writer(event_log_mode="failures_only")
        self.assertFalse(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.command",
                msg={"ok": True},
            )
        )
        self.assertTrue(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.command",
                msg={"ok": False},
            )
        )
        self.assertFalse(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.log",
                msg={"severity": "info"},
            )
        )
        self.assertTrue(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.log",
                msg={"severity": "error"},
            )
        )

    def test_should_keep_event_none(self) -> None:
        writer = self._make_writer(event_log_mode="none")
        self.assertFalse(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.command",
                msg={"ok": False},
            )
        )
        self.assertFalse(
            writer._should_keep_event(  # noqa: SLF001
                topic="manager.log",
                msg={"severity": "critical"},
            )
        )

    def test_measurement_schema_capabilities_hidden_when_not_configured(self) -> None:
        writer = self._make_writer(event_log_mode="all")
        member_names = set()
        for member in writer._hdf_capability_members():  # noqa: SLF001
            name = getattr(member, "name", None)
            if isinstance(name, str):
                member_names.add(name)
                continue
            if isinstance(member, dict):
                raw = member.get("name")
                if isinstance(raw, str):
                    member_names.add(raw)
        self.assertNotIn("hdf.measurement.schema.get", member_names)
        self.assertNotIn("hdf.measurement.note", member_names)
        self.assertIn("hdf.writing.start", member_names)
        self.assertIn("hdf.writing.stop", member_names)

    def test_measurement_schema_capabilities_present_when_configured(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            schema_path = Path(td) / "measurement.yaml"
            schema_path.write_text(
                yaml.safe_dump(
                    {
                        "version": 1,
                        "profiles": [],
                        "notes": {"fields": []},
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            writer = self._make_writer(
                event_log_mode="all",
                measurement_schema_path=str(schema_path),
            )
            member_names = set()
            for member in writer._hdf_capability_members():  # noqa: SLF001
                name = getattr(member, "name", None)
                if isinstance(name, str):
                    member_names.add(name)
                    continue
                if isinstance(member, dict):
                    raw = member.get("name")
                    if isinstance(raw, str):
                        member_names.add(raw)
            self.assertIn("hdf.measurement.schema.get", member_names)
            self.assertIn("hdf.measurement.note", member_names)
            self.assertIn("hdf.writing.start", member_names)
            self.assertIn("hdf.writing.stop", member_names)


class HdfWriterSequencerTests(unittest.TestCase):
    def test_lifecycle_start_appends_row_and_queues_yaml_snapshot(self) -> None:
        writer = HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "test.h5"
            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                _drop_run_in_progress_checks(writer)
                writer._bg_thread = threading.Thread()  # noqa: SLF001
                writer._capture_sequencer_yaml_snapshot = (  # type: ignore[method-assign]
                    lambda **_kwargs: (_ for _ in ()).throw(
                        AssertionError("loaded_yaml RPC must not run inline")
                    )
                )
                writer._handle_sequencer_lifecycle(  # noqa: SLF001
                    {
                        "version": 1,
                        "process_id": "sequencer",
                        "event": "start",
                        "ok": True,
                        "source": "rpc",
                        "message": "sequencer started",
                        "ts": {"t_wall": 1.0, "t_mono": 2.0},
                    }
                )

                assert writer._sequencer_events_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_events_ds.shape[0]), 1)  # noqa: SLF001
                row = writer._sequencer_events_ds[0]  # noqa: SLF001
                self.assertEqual(int(row["yaml_snapshot_id"]), -1)
                self.assertEqual(_as_text(row["event"]), "start")
                self.assertEqual(_as_text(row["source"]), "rpc")
                self.assertTrue(bool(row["ok"]))
                req = writer._bg_queue.get_nowait()  # noqa: SLF001
                self.assertIsInstance(req, _CaptureSequencerYamlRequest)
                self.assertEqual(req.process_id, "sequencer")

    def test_bg_sequencer_yaml_capture_writes_snapshot(self) -> None:
        writer = HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "test.h5"
            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                req = _CaptureSequencerYamlRequest(
                    process_id="sequencer",
                    measurement_id=writer._measurement_id or "",  # noqa: SLF001
                )
                with patch.object(
                    hdf_writer_module,
                    "_manager_rpc",
                    return_value={
                        "ok": True,
                        "result": {
                            "loaded": True,
                            "text": "steps: []",
                            "source": "library://test",
                        },
                    },
                ):
                    writer._dispatch_bg_request(req)  # noqa: SLF001

                assert writer._sequencer_yaml_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_yaml_ds.shape[0]), 1)  # noqa: SLF001
                row = writer._sequencer_yaml_ds[0]  # noqa: SLF001
                self.assertEqual(int(row["snapshot_id"]), 0)
                self.assertEqual(_as_text(row["process_id"]), "sequencer")
                self.assertEqual(_as_text(row["source"]), "library://test")
                self.assertEqual(_as_text(row["text"]), "steps: []")

    def test_bg_sequencer_yaml_capture_failure_records_event(self) -> None:
        writer = HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "test.h5"
            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                req = _CaptureSequencerYamlRequest(
                    process_id="sequencer",
                    measurement_id=writer._measurement_id or "",  # noqa: SLF001
                )
                with patch.object(
                    hdf_writer_module,
                    "_manager_rpc",
                    side_effect=RuntimeError("temporarily unavailable"),
                ):
                    writer._dispatch_bg_request(req)  # noqa: SLF001

                assert writer._sequencer_events_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_events_ds.shape[0]), 1)  # noqa: SLF001
                row = writer._sequencer_events_ds[0]  # noqa: SLF001
                self.assertEqual(_as_text(row["event"]), "yaml_snapshot_failed")
                self.assertFalse(bool(row["ok"]))
                self.assertIn("loaded_yaml rpc failed", _as_text(row["message"]))

    def test_bg_sequencer_yaml_capture_stale_failure_is_skipped(self) -> None:
        writer = HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "test.h5"
            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                old_measurement_id = writer._measurement_id or ""  # noqa: SLF001
                writer._measurement_id = "new-measurement"  # noqa: SLF001
                req = _CaptureSequencerYamlRequest(
                    process_id="sequencer",
                    measurement_id=old_measurement_id,
                )
                with patch.object(
                    hdf_writer_module,
                    "_manager_rpc",
                    side_effect=RuntimeError("temporarily unavailable"),
                ):
                    writer._dispatch_bg_request(req)  # noqa: SLF001

                assert writer._sequencer_events_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_events_ds.shape[0]), 0)  # noqa: SLF001


    def _make_configured_writer(self, h5: h5py.File) -> HdfWriter:
        writer = HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )
        writer._configure_active_file(  # noqa: SLF001
            h5,
            write_every_s=1.0,
            load_manager_state=False,
            measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                profile_id=None,
                values=None,
                require_profile=False,
            ),
        )
        return writer

    def test_lifecycle_start_passes_run_id_to_yaml_capture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                _drop_run_in_progress_checks(writer)
                writer._bg_thread = threading.Thread()  # noqa: SLF001
                writer._handle_sequencer_lifecycle(  # noqa: SLF001
                    {
                        "process_id": "sequencer",
                        "event": "start",
                        "ok": True,
                        "payload": {"run_id": 3},
                        "ts": {"t_wall": 1.0, "t_mono": 2.0},
                    }
                )
                req = writer._bg_queue.get_nowait()  # noqa: SLF001
                self.assertIsInstance(req, _CaptureSequencerYamlRequest)
                self.assertEqual(req.run_id, 3)

    def test_lifecycle_start_records_vars_override_and_vars(self) -> None:
        # The YAML snapshot has only the vars as written; the start event row
        # is where a run's overrides and effective vars are on record.
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                writer._bg_thread = threading.Thread()  # noqa: SLF001
                writer._handle_sequencer_lifecycle(  # noqa: SLF001
                    {
                        "process_id": "sequencer",
                        "event": "start",
                        "ok": True,
                        "payload": {
                            "run_id": 3,
                            "vars_override": {"n_traces": 3},
                            "vars": {"n_traces": 3, "total_traces": 6},
                        },
                        "ts": {"t_wall": 1.0, "t_mono": 2.0},
                    }
                )

                assert writer._sequencer_events_ds is not None  # noqa: SLF001
                row = writer._sequencer_events_ds[0]  # noqa: SLF001
                self.assertEqual(_as_text(row["event"]), "start")
                payload = json.loads(_as_text(row["payload_json"]))["payload"]
                self.assertEqual(payload["vars_override"], {"n_traces": 3})
                self.assertEqual(payload["vars"], {"n_traces": 3, "total_traces": 6})

    def test_yaml_capture_links_snapshot_to_run_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                req = _CaptureSequencerYamlRequest(
                    process_id="sequencer",
                    measurement_id=writer._measurement_id or "",  # noqa: SLF001
                    run_id=3,
                )
                with patch.object(
                    hdf_writer_module,
                    "_manager_rpc",
                    return_value={
                        "ok": True,
                        "result": {
                            "loaded": True,
                            "text": "steps: []",
                            "source": "library://test",
                            "run_id": 3,
                        },
                    },
                ):
                    writer._dispatch_bg_request(req)  # noqa: SLF001

                assert writer._sequencer_yaml_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_yaml_ds.shape[0]), 1)  # noqa: SLF001
                assert writer._sequencer_events_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_events_ds.shape[0]), 1)  # noqa: SLF001
                row = writer._sequencer_events_ds[0]  # noqa: SLF001
                self.assertEqual(_as_text(row["event"]), "yaml_snapshot")
                self.assertTrue(bool(row["ok"]))
                self.assertEqual(int(row["yaml_snapshot_id"]), 0)
                payload = json.loads(_as_text(row["payload_json"]))
                self.assertEqual(payload["run_id"], 3)
                self.assertEqual(payload["snapshot_id"], 0)

    def test_yaml_capture_rejects_snapshot_of_a_different_run(self) -> None:
        # A reload between start and the async capture resets loaded_yaml's
        # run_id; the stale text must not be recorded against this run.
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                req = _CaptureSequencerYamlRequest(
                    process_id="sequencer",
                    measurement_id=writer._measurement_id or "",  # noqa: SLF001
                    run_id=3,
                )
                with patch.object(
                    hdf_writer_module,
                    "_manager_rpc",
                    return_value={
                        "ok": True,
                        "result": {"loaded": True, "text": "steps: []", "run_id": None},
                    },
                ):
                    writer._dispatch_bg_request(req)  # noqa: SLF001

                assert writer._sequencer_yaml_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_yaml_ds.shape[0]), 0)  # noqa: SLF001
                assert writer._sequencer_events_ds is not None  # noqa: SLF001
                row = writer._sequencer_events_ds[0]  # noqa: SLF001
                self.assertEqual(_as_text(row["event"]), "yaml_snapshot_failed")
                self.assertIn("not started run 3", _as_text(row["message"]))

    @staticmethod
    def _sequencer_rpc(
        status: dict, *, yaml_run_id: int | None = 7
    ) -> "tuple[list[str], object]":
        """Fake `_manager_rpc` answering sequencer.status and loaded_yaml."""
        calls: list[str] = []

        def fake(_ctx, _endpoint, req, timeout_ms):  # noqa: ANN001, ARG001
            kind = req["request"]["type"]
            calls.append(kind)
            if kind == "sequencer.status":
                return {"ok": True, "result": status}
            if kind == "sequencer.loaded_yaml":
                return {
                    "ok": True,
                    "result": {
                        "loaded": True,
                        "text": "steps: []",
                        "source": "library://scan",
                        "run_id": yaml_run_id,
                    },
                }
            raise AssertionError(f"unexpected rpc {kind}")

        return calls, fake

    @staticmethod
    def _take_run_in_progress_check(writer: HdfWriter) -> _RecordRunInProgressRequest:
        req = writer._bg_queue.get_nowait()  # noqa: SLF001
        assert isinstance(req, _RecordRunInProgressRequest)
        return req

    def test_opening_a_file_queues_a_run_in_progress_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                req = self._take_run_in_progress_check(writer)
                self.assertEqual(req.process_id, "sequencer")
                self.assertEqual(req.measurement_id, writer._measurement_id)  # noqa: SLF001
                self.assertTrue(req.measurement_id)

    def test_file_opened_during_a_run_records_run_and_yaml(self) -> None:
        for state in ("RUNNING", "PAUSED", "STOP_REQUESTED"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as td:
                with h5py.File(Path(td) / "test.h5", "w") as h5:
                    writer = self._make_configured_writer(h5)
                    req = self._take_run_in_progress_check(writer)
                    calls, fake = self._sequencer_rpc(
                        {
                            "state": state,
                            "run_id": 7,
                            "vars": {"n": 3, "total": 6},
                            "vars_override": {"n": 3},
                            "active_sequence_id": "scan",
                            "loaded_source": "library://scan",
                            "context_columns": {"n": "int64"},
                        }
                    )
                    with patch.object(hdf_writer_module, "_manager_rpc", fake):
                        writer._dispatch_bg_request(req)  # noqa: SLF001

                    self.assertEqual(
                        calls, ["sequencer.status", "sequencer.loaded_yaml"]
                    )
                    events = writer._sequencer_events_ds  # noqa: SLF001
                    assert events is not None
                    self.assertEqual(int(events.shape[0]), 2)
                    row = events[0]
                    self.assertEqual(_as_text(row["event"]), "run_in_progress")
                    self.assertEqual(_as_text(row["source"]), "hdf_writer")
                    payload = json.loads(_as_text(row["payload_json"]))
                    self.assertEqual(payload["run_id"], 7)
                    self.assertEqual(payload["state"], state)
                    self.assertEqual(payload["vars_override"], {"n": 3})
                    self.assertEqual(payload["vars"], {"n": 3, "total": 6})
                    self.assertEqual(payload["active_sequence_id"], "scan")
                    self.assertEqual(payload["loaded_source"], "library://scan")
                    self.assertEqual(payload["context_columns"], {"n": "int64"})
                    link = events[1]
                    self.assertEqual(_as_text(link["event"]), "yaml_snapshot")
                    self.assertEqual(
                        json.loads(_as_text(link["payload_json"]))["run_id"], 7
                    )
                    yaml_ds = writer._sequencer_yaml_ds  # noqa: SLF001
                    assert yaml_ds is not None
                    self.assertEqual(int(yaml_ds.shape[0]), 1)
                    self.assertEqual(_as_text(yaml_ds[0]["text"]), "steps: []")

    def test_file_opened_while_idle_records_nothing(self) -> None:
        for state in ("IDLE", "STOPPED", "ERROR"):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as td:
                with h5py.File(Path(td) / "test.h5", "w") as h5:
                    writer = self._make_configured_writer(h5)
                    req = self._take_run_in_progress_check(writer)
                    calls, fake = self._sequencer_rpc({"state": state, "run_id": 7})
                    with patch.object(hdf_writer_module, "_manager_rpc", fake):
                        writer._dispatch_bg_request(req)  # noqa: SLF001
                    self.assertEqual(calls, ["sequencer.status"])
                    assert writer._sequencer_events_ds is not None  # noqa: SLF001
                    self.assertEqual(int(writer._sequencer_events_ds.shape[0]), 0)  # noqa: SLF001

    def test_failed_check_is_recorded_in_the_file(self) -> None:
        cases = (
            ({"side_effect": TimeoutError("no reply")}, "no reply"),
            (
                {
                    "return_value": {
                        "ok": False,
                        "error": {"code": "timeout", "message": "process busy"},
                    }
                },
                "process busy",
            ),
            ({"return_value": {"ok": True, "result": None}}, "missing result"),
        )
        for rpc, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as td:
                with h5py.File(Path(td) / "test.h5", "w") as h5:
                    writer = self._make_configured_writer(h5)
                    req = self._take_run_in_progress_check(writer)
                    with patch.object(hdf_writer_module, "_manager_rpc", **rpc):
                        writer._dispatch_bg_request(req)  # noqa: SLF001
                    events = writer._sequencer_events_ds  # noqa: SLF001
                    assert events is not None
                    self.assertEqual(int(events.shape[0]), 1)
                    row = events[0]
                    self.assertEqual(
                        _as_text(row["event"]), "run_in_progress_check_failed"
                    )
                    self.assertFalse(bool(row["ok"]))
                    self.assertIn(expected, _as_text(row["message"]))
                    self.assertEqual(
                        writer._error_counts.get("run_in_progress.status_rpc"), 1  # noqa: SLF001
                    )

    def test_no_sequencer_in_stack_records_nothing(self) -> None:
        for code in ("unknown_process", "process_not_running"):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as td:
                with h5py.File(Path(td) / "test.h5", "w") as h5:
                    writer = self._make_configured_writer(h5)
                    req = self._take_run_in_progress_check(writer)
                    with patch.object(
                        hdf_writer_module,
                        "_manager_rpc",
                        return_value={"ok": False, "error": {"code": code}},
                    ):
                        writer._dispatch_bg_request(req)  # noqa: SLF001
                    assert writer._sequencer_events_ds is not None  # noqa: SLF001
                    self.assertEqual(int(writer._sequencer_events_ds.shape[0]), 0)  # noqa: SLF001

    def test_full_queue_at_file_open_is_recorded_in_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = HdfWriter(
                    out_dir="data",
                    filename=None,
                    manager_rpc="tcp://127.0.0.1:65531",
                    manager_pub="tcp://127.0.0.1:65532",
                    rpc_timeout_ms=2000,
                    timezone="America/Chicago",
                    rcvhwm=1000,
                    write_every_s=1.0,
                    buffer_max_messages=1000,
                    flush_every_n=10,
                    flush_every_s=1.0,
                    disabled_devices=[],
                )
                writer._bg_queue = queue.Queue(maxsize=1)  # noqa: SLF001
                writer._bg_queue.put_nowait(_FlushBatch())  # noqa: SLF001
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None, values=None, require_profile=False
                    ),
                )
                events = writer._sequencer_events_ds  # noqa: SLF001
                assert events is not None
                self.assertEqual(int(events.shape[0]), 1)
                self.assertEqual(
                    _as_text(events[0]["event"]), "run_in_progress_check_failed"
                )
                self.assertIn("queue full", _as_text(events[0]["message"]))

    def test_check_for_a_replaced_file_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                req = self._take_run_in_progress_check(writer)
                req.measurement_id = "an-older-file"
                calls, fake = self._sequencer_rpc({"state": "RUNNING", "run_id": 7})
                with patch.object(hdf_writer_module, "_manager_rpc", fake):
                    writer._dispatch_bg_request(req)  # noqa: SLF001
                self.assertEqual(calls, ["sequencer.status"])
                assert writer._sequencer_events_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._sequencer_events_ds.shape[0]), 0)  # noqa: SLF001

    def test_start_event_after_run_in_progress_skips_second_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                req = self._take_run_in_progress_check(writer)
                _calls, fake = self._sequencer_rpc({"state": "RUNNING", "run_id": 7})
                with patch.object(hdf_writer_module, "_manager_rpc", fake):
                    writer._dispatch_bg_request(req)  # noqa: SLF001
                writer._bg_thread = threading.Thread()  # noqa: SLF001
                writer._handle_sequencer_lifecycle(  # noqa: SLF001
                    {
                        "process_id": "sequencer",
                        "event": "start",
                        "ok": True,
                        "payload": {"run_id": 7},
                        "ts": {"t_wall": 1.0, "t_mono": 2.0},
                    }
                )
                events = writer._sequencer_events_ds  # noqa: SLF001
                assert events is not None
                self.assertEqual(
                    [_as_text(row["event"]) for row in events[:]],
                    ["run_in_progress", "yaml_snapshot", "start"],
                )
                self.assertTrue(writer._bg_queue.empty())  # noqa: SLF001

    def test_run_in_progress_after_start_event_records_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "test.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                req = self._take_run_in_progress_check(writer)
                writer._bg_thread = threading.Thread()  # noqa: SLF001
                writer._handle_sequencer_lifecycle(  # noqa: SLF001
                    {
                        "process_id": "sequencer",
                        "event": "start",
                        "ok": True,
                        "payload": {"run_id": 7},
                        "ts": {"t_wall": 1.0, "t_mono": 2.0},
                    }
                )
                calls, fake = self._sequencer_rpc({"state": "RUNNING", "run_id": 7})
                with patch.object(hdf_writer_module, "_manager_rpc", fake):
                    writer._dispatch_bg_request(req)  # noqa: SLF001
                self.assertEqual(calls, ["sequencer.status"])
                events = writer._sequencer_events_ds  # noqa: SLF001
                assert events is not None
                self.assertEqual(
                    [_as_text(row["event"]) for row in events[:]], ["start"]
                )

    def test_rotate_during_a_run_records_it_in_the_new_file_only(self) -> None:
        with _temp_dir() as td:
            writer = _make_bg_test_writer()
            writer._out_dir = Path(td)  # noqa: SLF001
            writer._start_writing_file(filename="old.h5")  # noqa: SLF001
            first = self._take_run_in_progress_check(writer)
            # The run started while old.h5 was open: its start event is there.
            writer._bg_thread = threading.Thread()  # noqa: SLF001
            writer._handle_sequencer_lifecycle(  # noqa: SLF001
                {
                    "process_id": "sequencer",
                    "event": "start",
                    "ok": True,
                    "payload": {"run_id": 7},
                    "ts": {"t_wall": 1.0, "t_mono": 2.0},
                }
            )
            writer._bg_queue.get_nowait()  # the start event's YAML capture  # noqa: SLF001
            writer._bg_thread = None  # noqa: SLF001

            writer._rotate_file(filename="new.h5")  # noqa: SLF001
            second = self._take_run_in_progress_check(writer)
            self.assertNotEqual(second.measurement_id, first.measurement_id)
            self.assertTrue(writer._bg_queue.empty())  # noqa: SLF001

            calls, fake = self._sequencer_rpc({"state": "RUNNING", "run_id": 7})
            with patch.object(hdf_writer_module, "_manager_rpc", fake):
                # The old file's check is stale now and writes nothing.
                writer._dispatch_bg_request(first)  # noqa: SLF001
                writer._dispatch_bg_request(second)  # noqa: SLF001
            self.assertEqual(
                calls,
                ["sequencer.status", "sequencer.status", "sequencer.loaded_yaml"],
            )
            writer._stop_writing_file()  # noqa: SLF001

            with h5py.File(Path(td) / "old.h5", "r") as old:
                old_events = [
                    _as_text(row["event"]) for row in old["sequencer/events"][:]
                ]
            with h5py.File(Path(td) / "new.h5", "r") as new:
                new_events = [
                    _as_text(row["event"]) for row in new["sequencer/events"][:]
                ]
                self.assertEqual(int(new["sequencer/yaml_snapshots"].shape[0]), 1)
            self.assertEqual(old_events, ["start"])
            self.assertEqual(new_events, ["run_in_progress", "yaml_snapshot"])

    def test_failed_rotate_queues_no_check(self) -> None:
        with _temp_dir() as td:
            writer = _make_bg_test_writer()
            writer._out_dir = Path(td)  # noqa: SLF001
            writer._start_writing_file(filename="old.h5")  # noqa: SLF001
            self._take_run_in_progress_check(writer)
            writer._process_id = "hdf_writer"  # noqa: SLF001
            writer._fetch_config_with_backoff = lambda **k: None  # type: ignore[method-assign]  # noqa: SLF001,E731

            with self.assertRaises(RuntimeError):
                writer._rotate_file(filename="new.h5")  # noqa: SLF001

            self.assertTrue(writer._bg_queue.empty())  # noqa: SLF001
            writer._stop_writing_file()  # noqa: SLF001

    def test_new_file_records_the_same_run_again(self) -> None:
        # The run id set is per file: a rotated file gets its own record.
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "first.h5", "w") as h5:
                writer = self._make_configured_writer(h5)
                writer._file_recorded_run_ids.add(7)  # noqa: SLF001
            with h5py.File(Path(td) / "second.h5", "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None, values=None, require_profile=False
                    ),
                )
                self.assertEqual(writer._file_recorded_run_ids, set())  # noqa: SLF001


class HdfWriterStrictStreamTests(unittest.TestCase):
    @staticmethod
    def _make_writer() -> HdfWriter:
        return HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    @staticmethod
    def _configure(writer: HdfWriter, h5: h5py.File) -> None:
        writer._configure_active_file(  # noqa: SLF001
            h5,
            write_every_s=1.0,
            load_manager_state=False,
            measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                profile_id=None,
                values=None,
                require_profile=False,
            ),
        )
        writer._bg_thread = threading.current_thread()  # noqa: SLF001

    def test_stream_expect_creates_group_attrs_before_data(self) -> None:
        writer = self._make_writer()
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "strict.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure(writer, h5)
                resp = writer._rpc_hdf_streams_expect(  # noqa: SLF001
                    {
                        "params": {
                            "streams": [
                                {
                                    "device_id": "fs740",
                                    "stream": "timestamps",
                                    "expected_count": 1380,
                                }
                            ],
                            "context_id": 7,
                            "strict": True,
                        }
                    }
                )

                self.assertTrue(resp["ok"])
                group = h5["streams/fs740/timestamps"]
                self.assertEqual(int(group.attrs["expected_count"]), 1380)
                self.assertTrue(bool(group.attrs["strict_required"]))
                self.assertEqual(int(group.attrs["context_id"]), 7)
                self.assertEqual(int(group.attrs["rows_written_total"]), 0)

    def test_acquisition_persists_contexts_and_written_counts_before_finalize(self) -> None:
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        key = ("pxie", "waveforms")
        frames = np.arange(16, dtype=np.int16).reshape(2, 2, 4)
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "live.h5", "w") as h5:
                self._configure(writer, h5)
                for context_id in (7, 8):
                    reply = writer._rpc_hdf_streams_expect(  # noqa: SLF001
                        {
                            "params": {
                                "streams": ["pxie.waveforms"],
                                "context_id": context_id,
                                "strict": True,
                            }
                        }
                    )
                    self.assertTrue(reply["ok"], reply)
                group = h5["streams/pxie/waveforms"]
                self.assertNotIn("expected_context_ids_json", group.attrs)
                np.testing.assert_array_equal(group["expected_context_ids"][...], [7, 8])
                self.assertEqual(int(group.attrs["rows_written_total"]), 0)
                with (
                    writer._h5_lock,
                    patch.object(  # noqa: SLF001
                        writer, "_finalize_strict_streams_locked"
                    ) as finalize,
                ):
                    writer._write_stream_buffers_batch(  # noqa: SLF001
                        {
                            key: {
                                "data": [frame.tobytes() for frame in frames],
                                "seq": [1, 2],
                                "t0_mono_ns": [1, 2],
                                "t0_wall_ns": [1, 2],
                                "context_id": [7, 8],
                            }
                        },
                        stream_meta={key: {"dtype": "int16", "shape": (2, 4), "session": 1}},
                    )
                    finalize.assert_not_called()
                self.assertEqual(int(group.attrs["rows_written_total"]), 2)
                np.testing.assert_array_equal(group["expected_context_ids"][...], [7, 8])
                np.testing.assert_array_equal(group["session_001/data"][...], frames)
                self.assertEqual(
                    writer._stream_context_counters[(7, *key)]["rows_written_total"], 1
                )  # noqa: SLF001
                self.assertEqual(
                    writer._stream_context_counters[(8, *key)]["rows_written_total"], 1
                )  # noqa: SLF001
                writer._stream_counters[key]["chunk_ready_seen_total"] = 2  # noqa: SLF001
                with writer._h5_lock:  # noqa: SLF001
                    writer._finalize_strict_streams_locked()  # noqa: SLF001
                self.assertEqual(
                    json.loads(group.attrs["expected_context_ids_json"]), [7, 8]
                )

    def test_many_contexts_finalize_once_per_stream_without_changing_results(self) -> None:
        contexts = 1200
        keys = [("pxie", "waveforms"), ("fs740", "timestamps")]
        for has_gap in (False, True):
            with self.subTest(has_gap=has_gap), tempfile.TemporaryDirectory() as td:
                writer = self._make_writer()
                self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
                path = Path(td) / "many.h5"
                with h5py.File(path, "w") as h5:
                    self._configure(writer, h5)
                    for key in keys:
                        writer._stream_counters[key] = {  # noqa: SLF001
                            "chunk_ready_seen_total": contexts,
                            "rows_written_total": contexts,
                            "seq_gap_total": int(has_gap),
                        }
                        for context_id in range(contexts):
                            context_key = (context_id, *key)
                            writer._stream_expectations_by_context[context_key] = {  # noqa: SLF001
                                "strict": True,
                                "expected_count": 1,
                            }
                            writer._stream_context_counters[context_key] = {  # noqa: SLF001
                                "rows_written_total": 1,
                            }
                        # Non-strict contexts must remain in the context ID
                        # metadata, but must not introduce validation errors.
                        writer._stream_expectations_by_context[(contexts, *key)] = {  # noqa: SLF001
                            "strict": False,
                            "expected_count": 100,
                        }
                    with (
                        writer._h5_lock,
                        patch.object(  # noqa: SLF001
                            writer,
                            "_persist_stream_attrs",
                            wraps=writer._persist_stream_attrs,  # noqa: SLF001
                        ) as streams,
                        patch.object(
                            writer,
                            "_persist_acquisition_attrs",
                            wraps=writer._persist_acquisition_attrs,  # noqa: SLF001
                        ) as acquisition,
                        patch.object(writer, "publish_telemetry"),
                    ):
                        writer._finalize_strict_streams_locked()  # noqa: SLF001
                        self.assertEqual(streams.call_count, len(keys))
                        self.assertEqual(acquisition.call_count, 1)
                        errors = json.loads(h5.attrs["hdf_strict_stream_errors_json"])
                        self.assertEqual(len(errors), contexts * len(keys) if has_gap else 0)
                        self.assertEqual(bool(h5.attrs["acquisition_ok"]), not has_gap)
                        self.assertEqual(
                            json.loads(
                                writer._measurement_group.attrs["hdf_strict_stream_errors_json"]
                            ),  # noqa: SLF001
                            errors,
                        )
                        if has_gap:
                            self.assertEqual(
                                errors[0],
                                {
                                    "device_id": "pxie",
                                    "stream": "waveforms",
                                    "reason": "required stream has sequence gaps",
                                    "context_id": 0,
                                    "expected_count": 1,
                                    "rows_written": 1,
                                },
                            )
                            self.assertEqual(errors[-1]["context_id"], contexts - 1)
                        for device, stream in keys:
                            group = h5[f"streams/{device}/{stream}"]
                            self.assertEqual(int(group.attrs["rows_written_total"]), contexts)
                            self.assertEqual(
                                json.loads(group.attrs["expected_context_ids_json"]),
                                list(range(contexts + 1)),
                            )
                        # Retry/finalization at another boundary must retain
                        # exactly the same errors, not append duplicates.
                        streams.reset_mock()
                        acquisition.reset_mock()
                        writer._finalize_strict_streams_locked()  # noqa: SLF001
                        self.assertEqual(streams.call_count, len(keys))
                        self.assertEqual(acquisition.call_count, 1)
                        self.assertEqual(
                            json.loads(h5.attrs["hdf_strict_stream_errors_json"]), errors
                        )
                # Detect the former repeated variable-length metadata writes
                # without depending on machine-specific timing thresholds.
                self.assertLess(path.stat().st_size, 2_000_000)

    def test_stream_expect_context_ids_are_live_numeric_and_scale_linearly(self) -> None:
        contexts = 3168
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "many_expectations.h5"
            with h5py.File(path, "w") as h5:
                self._configure(writer, h5)
                for context_id in range(contexts):
                    reply = writer._rpc_hdf_streams_expect(  # noqa: SLF001
                        {
                            "params": {
                                "streams": ["pxie.waveforms", "fs740.timestamps"],
                                "context_id": context_id,
                                "strict": False,
                            }
                        }
                    )
                    self.assertTrue(reply["ok"], reply)
                    if context_id % 100 == 99 or context_id == contexts - 1:
                        batch_start = (context_id // 100) * 100
                        batch_ids = list(range(batch_start, context_id + 1))
                        pxie_key = ("pxie", "waveforms")
                        fs740_key = ("fs740", "timestamps")
                        buffers = {
                            pxie_key: {
                                "data": [
                                    np.asarray([value], dtype=np.int16).tobytes()
                                    for value in batch_ids
                                ],
                                "seq": [value + 1 for value in batch_ids],
                                "t0_mono_ns": [value + 1 for value in batch_ids],
                                "t0_wall_ns": [value + 1 for value in batch_ids],
                                "context_id": batch_ids,
                            },
                            fs740_key: {
                                "data": [
                                    np.asarray([value], dtype=np.int64).tobytes()
                                    for value in batch_ids
                                ],
                                "seq": [value + 1 for value in batch_ids],
                                "t0_mono_ns": [value + 1 for value in batch_ids],
                                "t0_wall_ns": [value + 1 for value in batch_ids],
                                "context_id": batch_ids,
                            },
                        }
                        with writer._h5_lock:  # noqa: SLF001
                            writer._write_stream_buffers_batch(  # noqa: SLF001
                                buffers,
                                stream_meta={
                                    pxie_key: {"dtype": "int16", "shape": (1,), "session": 1},
                                    fs740_key: {"dtype": "int64", "shape": (1,), "session": 1},
                                },
                            )
                writer._rpc_hdf_streams_expect(  # noqa: SLF001
                    {
                        "params": {
                            "streams": ["pxie.waveforms"],
                            "context_id": -1,
                            "strict": False,
                        }
                    }
                )
                for stream_path in (
                    "streams/pxie/waveforms",
                    "streams/fs740/timestamps",
                ):
                    group = h5[stream_path]
                    self.assertNotIn("expected_context_ids_json", group.attrs)
                    expected_ids = np.arange(contexts)
                    if stream_path == "streams/pxie/waveforms":
                        expected_ids = np.append(expected_ids, -1)
                    np.testing.assert_array_equal(
                        group["expected_context_ids"][...], expected_ids
                    )
                # Repeated declarations update the expectation but do not add
                # another copy of the same context ID.
                reply = writer._rpc_hdf_streams_expect(  # noqa: SLF001
                    {
                        "params": {
                            "streams": ["pxie.waveforms"],
                            "context_id": 4,
                            "strict": True,
                            "expected_count": 1,
                        }
                    }
                )
                self.assertTrue(reply["ok"], reply)
                np.testing.assert_array_equal(
                    h5["streams/pxie/waveforms/expected_context_ids"][...],
                    np.append(np.arange(contexts), -1),
                )
                writer._stream_counters[("pxie", "waveforms")][
                    "chunk_ready_seen_total"
                ] = 1  # noqa: SLF001
                writer._stream_context_counters[(4, "pxie", "waveforms")][
                    "rows_written_total"
                ] = 1  # noqa: SLF001
                with writer._h5_lock:  # noqa: SLF001
                    writer._finalize_strict_streams_locked()  # noqa: SLF001
                    writer._finalize_strict_streams_locked()  # noqa: SLF001
                for stream_path in (
                    "streams/pxie/waveforms",
                    "streams/fs740/timestamps",
                ):
                    group = h5[stream_path]
                    expected_json_ids = list(range(contexts))
                    if stream_path == "streams/pxie/waveforms":
                        expected_json_ids.insert(0, -1)
                    self.assertEqual(
                        json.loads(group.attrs["expected_context_ids_json"]),
                        expected_json_ids,
                    )
            self.assertLess(path.stat().st_size, 2_000_000)

    def test_expected_context_id_append_retry_reuses_resized_slot(self) -> None:
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "retry.h5", "w") as h5:
                self._configure(writer, h5)
                key = ("pxie", "waveforms")

                class ResizeThenFail:
                    def __init__(self, dataset: h5py.Dataset) -> None:
                        self.dataset = dataset

                    @property
                    def shape(self) -> tuple[int, ...]:
                        return self.dataset.shape

                    def resize(self, shape: tuple[int, ...]) -> None:
                        self.dataset.resize(shape)

                    def __setitem__(self, index: int, value: int) -> None:
                        raise OSError("injected failure after resize")

                group = h5.require_group("streams/pxie/waveforms")
                dataset = group.create_dataset(
                    "expected_context_ids", shape=(0,), maxshape=(None,),
                    dtype=np.int64, chunks=(256,)
                )
                writer._expected_context_id_datasets[key] = ResizeThenFail(dataset)  # noqa: SLF001
                writer._expected_context_ids_seen[key] = set()  # noqa: SLF001
                writer._expected_context_ids_committed[key] = 0  # noqa: SLF001
                with self.assertRaisesRegex(OSError, "after resize"):
                    writer._append_expected_context_id(key, 7)  # noqa: SLF001
                writer._expected_context_id_datasets[key] = dataset  # noqa: SLF001
                writer._append_expected_context_id(key, 7)  # noqa: SLF001
                np.testing.assert_array_equal(dataset[...], [7])
                self.assertEqual(writer._expected_context_ids_committed[key], 1)  # noqa: SLF001

    def test_resize_failure_is_rolled_back_before_same_id_retry(self) -> None:
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "resize_retry.h5", "w") as h5:
                self._configure(writer, h5)
                key = ("pxie", "waveforms")
                dataset = h5.require_group("streams/pxie/waveforms").create_dataset(
                    "expected_context_ids",
                    shape=(0,),
                    maxshape=(None,),
                    dtype=np.int64,
                    chunks=(256,),
                )

                class ResizeThenRaise:
                    def __init__(self, target: h5py.Dataset) -> None:
                        self.target = target
                        self.fail_growth = True

                    @property
                    def shape(self) -> tuple[int, ...]:
                        return self.target.shape

                    def resize(self, shape: tuple[int, ...]) -> None:
                        self.target.resize(shape)
                        if shape[0] and self.fail_growth:
                            self.fail_growth = False
                            raise OSError("injected resize failure")

                    def __setitem__(self, index: int, value: int) -> None:
                        self.target[index] = value

                faulty = ResizeThenRaise(dataset)
                writer._expected_context_id_datasets[key] = faulty  # noqa: SLF001
                writer._expected_context_ids_seen[key] = set()  # noqa: SLF001
                writer._expected_context_ids_committed[key] = 0  # noqa: SLF001
                with self.assertRaisesRegex(OSError, "resize failure"):
                    writer._append_expected_context_id(key, 41)  # noqa: SLF001
                self.assertEqual(dataset.shape, (0,))
                self.assertIn((41, "pxie", "waveforms"), writer._expected_context_id_append_failures)  # noqa: SLF001
                writer._append_expected_context_id(key, 41)  # noqa: SLF001
                np.testing.assert_array_equal(dataset[...], [41])
                self.assertNotIn((41, "pxie", "waveforms"), writer._expected_context_id_append_failures)  # noqa: SLF001

    def test_rollback_failure_is_reported_and_finalization_retries_cleanup(self) -> None:
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "rollback_failure.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure(writer, h5)
                key = ("pxie", "waveforms")
                dataset = h5.require_group("streams/pxie/waveforms").create_dataset(
                    "expected_context_ids",
                    shape=(0,),
                    maxshape=(None,),
                    dtype=np.int64,
                    chunks=(256,),
                )

                class FailGrowthAndFirstRollback:
                    def __init__(self, target: h5py.Dataset) -> None:
                        self.target = target
                        self.rollback_failed = False

                    @property
                    def shape(self) -> tuple[int, ...]:
                        return self.target.shape

                    def resize(self, shape: tuple[int, ...]) -> None:
                        if not shape[0] and self.target.shape[0] and not self.rollback_failed:
                            self.rollback_failed = True
                            raise OSError("injected rollback failure")
                        self.target.resize(shape)
                        if shape[0]:
                            raise OSError("injected write extent failure")

                    def __setitem__(self, index: int, value: int) -> None:
                        self.target[index] = value

                faulty = FailGrowthAndFirstRollback(dataset)
                writer._expected_context_id_datasets[key] = faulty  # noqa: SLF001
                writer._expected_context_ids_seen[key] = set()  # noqa: SLF001
                writer._expected_context_ids_committed[key] = 0  # noqa: SLF001
                with self.assertRaisesRegex(OSError, "extent failure"):
                    writer._append_expected_context_id(key, 42)  # noqa: SLF001
                self.assertEqual(dataset.shape, (1,))
                self.assertIn("rollback failed", writer._expected_context_id_append_failures[(42, "pxie", "waveforms")])  # noqa: SLF001
                with writer._h5_lock:  # noqa: SLF001
                    with self.assertRaisesRegex(RuntimeError, "unresolved expected context ID"):
                        writer._finalize_strict_streams_locked()  # noqa: SLF001
                self.assertEqual(dataset.shape, (0,))
                self.assertFalse(bool(h5.attrs["acquisition_ok"]))
                errors = json.loads(_as_text(h5.attrs["hdf_strict_stream_errors_json"]))
                self.assertIn("rollback failed", errors[0]["reason"])

    def test_failed_expected_context_append_invalidates_finalized_file(self) -> None:
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "failed_append.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure(writer, h5)
                key = ("pxie", "waveforms")
                group = h5.require_group("streams/pxie/waveforms")
                dataset = group.create_dataset(
                    "expected_context_ids",
                    shape=(0,),
                    maxshape=(None,),
                    dtype=np.int64,
                    chunks=(256,),
                )

                class WriteThenFail:
                    def __init__(self, target: h5py.Dataset) -> None:
                        self.target = target
                        self.fail = True

                    @property
                    def shape(self) -> tuple[int, ...]:
                        return self.target.shape

                    def resize(self, shape: tuple[int, ...]) -> None:
                        self.target.resize(shape)

                    def __setitem__(self, index: int, value: int) -> None:
                        self.target[index] = value
                        if self.fail:
                            self.fail = False
                            raise OSError("injected write-then-raise")

                faulty = WriteThenFail(dataset)
                writer._expected_context_id_datasets[key] = faulty  # noqa: SLF001
                writer._expected_context_ids_seen[key] = set()  # noqa: SLF001
                writer._expected_context_ids_committed[key] = 0  # noqa: SLF001
                with self.assertRaisesRegex(OSError, "write-then-raise"):
                    writer._rpc_hdf_streams_expect(  # noqa: SLF001
                        {
                            "params": {
                                "streams": ["pxie.waveforms"],
                                "context_id": 12,
                                "strict": False,
                            }
                        }
                    )

                # The write did happen before the injected exception, but the
                # helper truncates it because assignment success is ambiguous.
                self.assertEqual(dataset.shape, (0,))
                self.assertNotIn((12, "pxie", "waveforms"), writer._stream_expectations_by_context)  # noqa: SLF001
                with writer._h5_lock:  # noqa: SLF001
                    for _ in range(2):
                        with self.assertRaisesRegex(RuntimeError, "unresolved expected context ID"):
                            writer._finalize_strict_streams_locked()  # noqa: SLF001

                self.assertFalse(bool(h5.attrs["acquisition_ok"]))
                self.assertFalse(bool(h5["measurement"].attrs["acquisition_ok"]))
                errors = json.loads(_as_text(h5.attrs["hdf_strict_stream_errors_json"]))
                self.assertEqual(len(errors), 1)
                self.assertEqual(errors[0]["context_id"], 12)
                self.assertEqual(
                    errors[0]["reason"],
                    "failed to persist expected context ID: injected write-then-raise",
                )
                self.assertEqual(
                    json.loads(group.attrs["expected_context_ids_json"]), []
                )
                np.testing.assert_array_equal(dataset[...], [])
                # A later successful retry can repair the audit dataset, but
                # it does not erase the already finalized acquisition error.
                writer._rpc_hdf_streams_expect(  # noqa: SLF001
                    {
                        "params": {
                            "streams": ["pxie.waveforms"],
                            "context_id": 12,
                            "strict": False,
                        }
                    }
                )
                with writer._h5_lock:  # noqa: SLF001
                    writer._finalize_strict_streams_locked()  # noqa: SLF001
                self.assertFalse(bool(h5.attrs["acquisition_ok"]))
                np.testing.assert_array_equal(dataset[...], [12])
            with h5py.File(h5_path, "r") as persisted:
                self.assertFalse(bool(persisted.attrs["acquisition_ok"]))
                self.assertFalse(bool(persisted["measurement"].attrs["acquisition_ok"]))
                np.testing.assert_array_equal(
                    persisted["streams/pxie/waveforms/expected_context_ids"][...], [12]
                )
                self.assertEqual(
                    json.loads(
                        persisted["streams/pxie/waveforms"].attrs[
                            "expected_context_ids_json"
                        ]
                    ),
                    [12],
                )

    def test_same_id_retry_clears_only_its_pending_append_failure(self) -> None:
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "retry_pending.h5", "w") as h5:
                self._configure(writer, h5)
                key = ("pxie", "waveforms")
                dataset = h5.require_group("streams/pxie/waveforms").create_dataset(
                    "expected_context_ids",
                    shape=(0,),
                    maxshape=(None,),
                    dtype=np.int64,
                    chunks=(256,),
                )

                class FailOnce:
                    def __init__(self, target: h5py.Dataset) -> None:
                        self.target = target
                        self.failures = 2

                    @property
                    def shape(self) -> tuple[int, ...]:
                        return self.target.shape

                    def resize(self, shape: tuple[int, ...]) -> None:
                        self.target.resize(shape)

                    def __setitem__(self, index: int, value: int) -> None:
                        if self.failures:
                            self.failures -= 1
                            raise OSError("injected one-time assignment failure")
                        self.target[index] = value

                faulty = FailOnce(dataset)
                writer._expected_context_id_datasets[key] = faulty  # noqa: SLF001
                writer._expected_context_ids_seen[key] = set()  # noqa: SLF001
                writer._expected_context_ids_committed[key] = 0  # noqa: SLF001
                request = {
                    "params": {
                        "streams": ["pxie.waveforms"],
                        "context_id": 21,
                        "strict": False,
                    }
                }
                with self.assertRaisesRegex(OSError, "one-time"):
                    writer._rpc_hdf_streams_expect(request)  # noqa: SLF001
                # Retrying a different ID leaves the first unresolved.
                with self.assertRaisesRegex(OSError, "one-time"):
                    writer._rpc_hdf_streams_expect(  # noqa: SLF001
                        {"params": {"streams": ["pxie.waveforms"], "context_id": 22}}
                    )
                self.assertIn((21, "pxie", "waveforms"), writer._expected_context_id_append_failures)  # noqa: SLF001
                self.assertIn((22, "pxie", "waveforms"), writer._expected_context_id_append_failures)  # noqa: SLF001
                # Once the injected fault has fired, retrying ID 21 commits it
                # and clears only that ID's pending failure.
                writer._rpc_hdf_streams_expect(request)  # noqa: SLF001
                self.assertNotIn((21, "pxie", "waveforms"), writer._expected_context_id_append_failures)  # noqa: SLF001
                self.assertIn((22, "pxie", "waveforms"), writer._expected_context_id_append_failures)  # noqa: SLF001
                np.testing.assert_array_equal(dataset[...], [21])

    def test_multiple_stream_expectation_failure_keeps_successful_prefix(self) -> None:
        writer = self._make_writer()
        self.addCleanup(writer._ctx.destroy, linger=0)  # noqa: SLF001
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "partial_rpc.h5", "w") as h5:
                self._configure(writer, h5)
                failed_key = ("fs740", "timestamps")
                failed_group = h5.require_group("streams/fs740/timestamps")
                failed_dataset = failed_group.create_dataset(
                    "expected_context_ids",
                    shape=(0,),
                    maxshape=(None,),
                    dtype=np.int64,
                    chunks=(256,),
                )

                class FailAssignment:
                    @property
                    def shape(self) -> tuple[int, ...]:
                        return failed_dataset.shape

                    def resize(self, shape: tuple[int, ...]) -> None:
                        failed_dataset.resize(shape)

                    def __setitem__(self, index: int, value: int) -> None:
                        raise OSError("second stream failed")

                writer._expected_context_id_datasets[failed_key] = FailAssignment()  # noqa: SLF001
                writer._expected_context_ids_seen[failed_key] = set()  # noqa: SLF001
                writer._expected_context_ids_committed[failed_key] = 0  # noqa: SLF001
                with self.assertRaisesRegex(OSError, "second stream failed"):
                    writer._rpc_hdf_streams_expect(  # noqa: SLF001
                        {
                            "params": {
                                "streams": ["pxie.waveforms", "fs740.timestamps"],
                                "context_id": 31,
                                "strict": False,
                            }
                        }
                    )
                self.assertIn(
                    (31, "pxie", "waveforms"),
                    writer._stream_expectations_by_context,  # noqa: SLF001
                )
                self.assertNotIn(
                    (31, "fs740", "timestamps"),
                    writer._stream_expectations_by_context,  # noqa: SLF001
                )
                with writer._h5_lock:  # noqa: SLF001
                    with self.assertRaisesRegex(RuntimeError, "unresolved expected context ID"):
                        writer._finalize_strict_streams_locked()  # noqa: SLF001
                np.testing.assert_array_equal(
                    h5["streams/pxie/waveforms/expected_context_ids"][...], [31]
                )
                self.assertEqual(
                    json.loads(h5["streams/pxie/waveforms"].attrs["expected_context_ids_json"]),
                    [31],
                )
                self.assertEqual(
                    json.loads(failed_group.attrs["expected_context_ids_json"]), []
                )

    def test_required_stream_never_seen_marks_acquisition_failed(self) -> None:
        writer = self._make_writer()
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "strict.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure(writer, h5)
                writer._rpc_hdf_streams_expect(  # noqa: SLF001
                    {
                        "params": {
                            "streams": [{"device_id": "fs740", "stream": "timestamps"}],
                            "context_id": 3,
                            "strict": True,
                        }
                    }
                )
                with writer._h5_lock:  # noqa: SLF001
                    writer._finalize_strict_streams_locked()  # noqa: SLF001

                self.assertFalse(bool(h5.attrs["acquisition_ok"]))
                errors = json.loads(_as_text(h5.attrs["hdf_strict_stream_errors_json"]))
                self.assertEqual(errors[0]["reason"], "required stream never seen")
                group = h5["streams/fs740/timestamps"]
                self.assertEqual(int(group.attrs["chunk_ready_seen_total"]), 0)
                self.assertIn(
                    "required stream never seen", _as_text(group.attrs["last_error"])
                )

    def test_complete_required_stream_remains_acquisition_ok(self) -> None:
        writer = self._make_writer()
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "strict.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure(writer, h5)
                writer._rpc_hdf_streams_expect(  # noqa: SLF001
                    {
                        "params": {
                            "streams": [
                                {
                                    "device_id": "pxie",
                                    "stream": "waveforms",
                                    "expected_count": 2,
                                }
                            ],
                            "context_id": 9,
                            "strict": True,
                        }
                    }
                )
                key = ("pxie", "waveforms")
                writer._bump_stream_counter(key, "chunk_ready_seen_total")  # noqa: SLF001
                writer._bump_stream_counter(key, "events_read_total", 2)  # noqa: SLF001
                writer._bump_stream_counter(key, "rows_written_total", 2)  # noqa: SLF001
                writer._bump_stream_context_counter(  # noqa: SLF001
                    (9, "pxie", "waveforms"),
                    "rows_written_total",
                    2,
                )
                writer._note_stream_seq(key, 1)  # noqa: SLF001
                writer._note_stream_seq(key, 2)  # noqa: SLF001
                with writer._h5_lock:  # noqa: SLF001
                    writer._persist_stream_attrs(key)  # noqa: SLF001
                    writer._finalize_strict_streams_locked()  # noqa: SLF001

                self.assertTrue(bool(h5.attrs["acquisition_ok"]))
                self.assertEqual(
                    json.loads(_as_text(h5.attrs["hdf_strict_stream_errors_json"])),
                    [],
                )
                group = h5["streams/pxie/waveforms"]
                self.assertEqual(int(group.attrs["rows_written_total"]), 2)

    def test_same_stream_expectations_are_validated_per_context(self) -> None:
        writer = self._make_writer()
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "strict.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure(writer, h5)
                for context_id in (3, 4):
                    writer._rpc_hdf_streams_expect(  # noqa: SLF001
                        {
                            "params": {
                                "streams": [
                                    {"device_id": "fs740", "stream": "timestamps"}
                                ],
                                "context_id": context_id,
                                "strict": True,
                            }
                        }
                    )
                key = ("fs740", "timestamps")
                writer._bump_stream_counter(key, "chunk_ready_seen_total")  # noqa: SLF001
                writer._bump_stream_counter(key, "events_read_total")  # noqa: SLF001
                writer._bump_stream_counter(key, "rows_written_total")  # noqa: SLF001
                writer._bump_stream_context_counter(  # noqa: SLF001
                    (4, "fs740", "timestamps"),
                    "rows_written_total",
                )
                with writer._h5_lock:  # noqa: SLF001
                    writer._persist_stream_attrs(key)  # noqa: SLF001
                    writer._finalize_strict_streams_locked()  # noqa: SLF001

                self.assertFalse(bool(h5.attrs["acquisition_ok"]))
                errors = json.loads(_as_text(h5.attrs["hdf_strict_stream_errors_json"]))
                self.assertIn(
                    {
                        "device_id": "fs740",
                        "stream": "timestamps",
                        "reason": "required stream seen but no rows written",
                        "context_id": 3,
                        "rows_written": 0,
                    },
                    errors,
                )
                self.assertNotIn(
                    {
                        "device_id": "fs740",
                        "stream": "timestamps",
                        "reason": "required stream seen but no rows written",
                        "context_id": 4,
                        "rows_written": 0,
                    },
                    errors,
                )


class HdfWriterMeasurementTests(unittest.TestCase):
    @staticmethod
    def _write_schema(path: Path) -> None:
        data = {
            "version": 1,
            "profiles": [
                {
                    "id": "frequency_scan",
                    "label": "Frequency Scan",
                    "fields": [
                        {"key": "measurement_name", "type": "string", "required": True},
                        {"key": "seed1_power_dbm", "type": "number", "required": True},
                    ],
                }
            ],
            "notes": {
                "fields": [
                    {
                        "key": "author",
                        "type": "string",
                        "required": True,
                        "options": ["alice", "bob"],
                        "allow_custom": True,
                    },
                    {
                        "key": "kind",
                        "type": "string",
                        "required": True,
                        "options": ["note", "issue"],
                    },
                    {"key": "message", "type": "string", "required": True},
                    {"key": "shot_count", "type": "integer", "required": False},
                ]
            },
        }
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    def test_measurement_schema_rpc_and_note_append(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            schema_path = root / "measurement.yaml"
            self._write_schema(schema_path)
            writer = HdfWriter(
                out_dir=str(root),
                filename=None,
                manager_rpc="tcp://127.0.0.1:65531",
                manager_pub="tcp://127.0.0.1:65532",
                rpc_timeout_ms=2000,
                timezone="America/Chicago",
                rcvhwm=1000,
                write_every_s=1.0,
                buffer_max_messages=1000,
                flush_every_n=10,
                flush_every_s=1.0,
                disabled_devices=[],
                measurement_schema_path=str(schema_path),
                event_log_mode="all",
            )

            h5_path = root / "test.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id="frequency_scan",
                    values={"measurement_name": "scan-A", "seed1_power_dbm": "-5.2"},
                    require_profile=True,
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )

                schema_resp = writer._handle_rpc(  # noqa: SLF001
                    {
                        "request_id": "s1",
                        "type": "hdf.measurement.schema.get",
                        "params": {},
                    }
                )
                self.assertTrue(bool(schema_resp.get("ok")))
                result = schema_resp.get("result")
                assert isinstance(result, dict)
                schema_obj = result.get("schema")
                assert isinstance(schema_obj, dict)
                self.assertEqual(schema_obj.get("version"), 1)

                note_resp = writer._handle_rpc(  # noqa: SLF001
                    {
                        "request_id": "n1",
                        "type": "hdf.measurement.note",
                        "params": {
                            "author": "alice",
                            "kind": "note",
                            "message": "beam looked stable",
                            "shot_count": "20",
                        },
                    }
                )
                self.assertTrue(bool(note_resp.get("ok")))
                assert writer._measurement_notes_ds is not None  # noqa: SLF001
                self.assertEqual(int(writer._measurement_notes_ds.shape[0]), 1)  # noqa: SLF001
                row = writer._measurement_notes_ds[0]  # noqa: SLF001
                self.assertEqual(_as_text(row["author"]), "alice")
                self.assertEqual(_as_text(row["kind"]), "note")
                self.assertEqual(_as_text(row["message"]), "beam looked stable")

    def test_rotate_requires_measurement_profile_when_schema_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            schema_path = root / "measurement.yaml"
            self._write_schema(schema_path)
            writer = HdfWriter(
                out_dir=str(root),
                filename=None,
                manager_rpc="tcp://127.0.0.1:65531",
                manager_pub="tcp://127.0.0.1:65532",
                rpc_timeout_ms=2000,
                timezone="America/Chicago",
                rcvhwm=1000,
                write_every_s=1.0,
                buffer_max_messages=1000,
                flush_every_n=10,
                flush_every_s=1.0,
                disabled_devices=[],
                measurement_schema_path=str(schema_path),
                event_log_mode="all",
            )
            h5_path = root / "test.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                rotate_resp = writer._handle_rpc(  # noqa: SLF001
                    {"request_id": "r1", "type": "hdf.rotate", "params": {}}
                )
                self.assertFalse(bool(rotate_resp.get("ok")))
                error_obj = rotate_resp.get("error")
                assert isinstance(error_obj, dict)
                self.assertEqual(error_obj.get("code"), "rotate_failed")
                self.assertIn(
                    "measurement_profile is required", str(error_obj.get("message"))
                )


class HdfWriterStorageSafetyTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_output_filename_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(td)
            cases = {
                "run": "run.h5",
                "run.h5": "run.h5",
                "run.hdf": "run.hdf",
                "run.hdf5": "run.hdf5",
                "run.H5": "run.H5",
                "run.custom": "run.custom",
                "dir.with.dots/run": "dir.with.dots/run.h5",
                "nested/run.hdf": "nested/run.hdf",
                "  run  ": "run.h5",
            }
            for supplied, expected in cases.items():
                for configured in (False, True):
                    with self.subTest(filename=supplied, configured=configured):
                        writer._filename = supplied if configured else None  # noqa: SLF001
                        actual = writer._resolve_output_path(  # noqa: SLF001
                            None if configured else supplied,
                            use_default_filename=False,
                        )
                        self.assertEqual(actual, Path(td) / expected)

            with patch.object(hdf_writer_module, "_default_filename", return_value="default.h5"):
                self.assertEqual(
                    writer._resolve_output_path(None, use_default_filename=True),  # noqa: SLF001
                    Path(td) / "default.h5",
                )

    def test_rotate_rejects_existing_filename(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            current_path = root / "current.h5"
            target_path = root / "existing.h5"
            target_path.write_bytes(b"already here")
            writer = self._make_writer(str(root))

            with h5py.File(current_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                resp = writer._handle_rpc(  # noqa: SLF001
                    {
                        "request_id": "r1",
                        "type": "hdf.rotate",
                        "params": {"filename": target_path.stem},
                    }
                )
                self.assertFalse(bool(resp.get("ok")))
                error_obj = resp.get("error")
                assert isinstance(error_obj, dict)
                self.assertEqual(error_obj.get("code"), "file_exists")
                self.assertEqual(str(writer._h5.filename), str(current_path))  # noqa: SLF001

    def test_start_writing_rejects_existing_filename(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target_path = root / "existing.h5"
            target_path.write_bytes(b"already here")
            writer = self._make_writer(str(root))

            with self.assertRaises(FileExistsError):
                writer._start_writing_file(  # noqa: SLF001
                    filename=target_path.stem,
                    disabled_devices=None,
                    measurement_profile=None,
                    measurement_values=None,
                )


class HdfWriterWritingControlTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_writing_stop_then_start_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            current_path = root / "current.h5"
            h5 = h5py.File(current_path, "w")
            try:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                stop_resp = writer._handle_rpc(  # noqa: SLF001
                    {"request_id": "w1", "type": "hdf.writing.stop", "params": {}}
                )
                self.assertTrue(bool(stop_resp.get("ok")))
                self.assertIsNone(writer._h5)  # noqa: SLF001
                stop_result = stop_resp.get("result")
                assert isinstance(stop_result, dict)
                self.assertFalse(bool(stop_result.get("already_stopped")))

                start_resp = writer._handle_rpc(  # noqa: SLF001
                    {
                        "request_id": "w2",
                        "type": "hdf.writing.start",
                        "params": {"filename": "resumed.h5"},
                    }
                )
                self.assertTrue(bool(start_resp.get("ok")))
                self.assertIsNotNone(writer._h5)  # noqa: SLF001
                assert writer._h5 is not None  # noqa: SLF001
                self.assertEqual(Path(writer._h5.filename).name, "resumed.h5")  # noqa: SLF001
            finally:
                writer.close()

    def test_writing_stop_is_idempotent_when_inactive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(str(Path(td)))
            resp = writer._handle_rpc(  # noqa: SLF001
                {"request_id": "w3", "type": "hdf.writing.stop", "params": {}}
            )
            self.assertTrue(bool(resp.get("ok")))
            result = resp.get("result")
            assert isinstance(result, dict)
            self.assertTrue(bool(result.get("already_stopped")))

    def test_writing_start_rejects_when_already_active(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5 = h5py.File(root / "active.h5", "w")
            try:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                resp = writer._handle_rpc(  # noqa: SLF001
                    {
                        "request_id": "w4",
                        "type": "hdf.writing.start",
                        "params": {"filename": "ignored.h5"},
                    }
                )
                self.assertFalse(bool(resp.get("ok")))
                error_obj = resp.get("error")
                assert isinstance(error_obj, dict)
                self.assertEqual(error_obj.get("code"), "already_writing")
            finally:
                writer.close()


class HdfWriterStreamBufferTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_write_stream_buffers_clears_context_id_on_missing_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "stream_missing_schema.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("cam1", "frames")
                writer._stream_buffers[key] = {  # noqa: SLF001
                    "data": [b"\x01\x02"],
                    "seq": [1],
                    "t0_mono_ns": [10],
                    "t0_wall_ns": [20],
                    "context_id": [30],
                }
                writer._write_stream_buffers()  # noqa: SLF001
                buf = writer._stream_buffers[key]  # noqa: SLF001
                self.assertEqual(buf["data"], [])
                self.assertEqual(buf["seq"], [])
                self.assertEqual(buf["t0_mono_ns"], [])
                self.assertEqual(buf["t0_wall_ns"], [])
                self.assertEqual(buf["context_id"], [])

    def test_write_stream_buffers_clears_context_id_on_bad_payload_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "stream_bad_payload.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("cam1", "frames")
                writer._stream_schema[key] = {"dtype": "uint16", "shape": (2,)}  # noqa: SLF001
                writer._stream_buffers[key] = {  # noqa: SLF001
                    "data": [b"\x01\x02\x03"],
                    "seq": [1],
                    "t0_mono_ns": [10],
                    "t0_wall_ns": [20],
                    "context_id": [30],
                }
                writer._write_stream_buffers()  # noqa: SLF001
                buf = writer._stream_buffers[key]  # noqa: SLF001
                self.assertEqual(buf["data"], [])
                self.assertEqual(buf["seq"], [])
                self.assertEqual(buf["t0_mono_ns"], [])
                self.assertEqual(buf["t0_wall_ns"], [])
                self.assertEqual(buf["context_id"], [])

    def test_write_stream_buffers_repairs_misaligned_context_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "stream_context_fix.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("cam1", "frames")
                writer._stream_schema[key] = {"dtype": "uint16", "shape": (1,)}  # noqa: SLF001
                writer._stream_buffers[key] = {  # noqa: SLF001
                    "data": [b"\x01\x00", b"\x02\x00"],
                    "seq": [1, 2],
                    "t0_mono_ns": [10, 11],
                    "t0_wall_ns": [20, 21],
                    "context_id": [30],
                }
                writer._write_stream_buffers()  # noqa: SLF001
                datasets = writer._stream_datasets[("cam1", "frames", 1)]  # noqa: SLF001
                self.assertEqual(list(datasets["context_id"][...]), [-1, -1])

    def test_write_stream_buffers_keeps_metadata_aligned_when_sorting(self) -> None:
        metadata_dtype = np.dtype(
            [("hardware_frame_id", "uint64"), ("trigger_time", "float64")]
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "stream_metadata.h5", "w") as h5:
                measurement_meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=measurement_meta,
                )
                key = ("cam1", "frames")
                writer._stream_schema[key] = {  # noqa: SLF001
                    "dtype": np.dtype("uint16"),
                    "shape": (1,),
                    "metadata_dtype": metadata_dtype,
                    "metadata_fields": [
                        {"name": "hardware_frame_id", "dtype": "uint64"},
                        {
                            "name": "trigger_time",
                            "dtype": "float64",
                            "units": "s",
                        },
                    ],
                }

                def encode(frame_id: int, trigger_time: float) -> bytes:
                    value = np.empty((), dtype=metadata_dtype)
                    value["hardware_frame_id"] = frame_id
                    value["trigger_time"] = trigger_time
                    return value.tobytes()

                writer._stream_buffers[key] = {  # noqa: SLF001
                    "data": [b"\x02\x00", b"\x01\x00"],
                    "seq": [2, 1],
                    "t0_mono_ns": [20, 10],
                    "t0_wall_ns": [40, 30],
                    "context_id": [200, 100],
                    "frame_metadata": [encode(12, 2.0), encode(11, 1.0)],
                }
                writer._write_stream_buffers()  # noqa: SLF001
                group = h5["streams/cam1/frames/session_001"]
                np.testing.assert_array_equal(group["seq"][:], [1, 2])
                np.testing.assert_array_equal(group["data"][:, 0], [1, 2])
                np.testing.assert_array_equal(group["hardware_frame_id"][:], [11, 12])
                np.testing.assert_array_equal(group["trigger_time"][:], [1.0, 2.0])
                self.assertEqual(group["trigger_time"].attrs["units"], "s")


class HdfWriterStreamSchemaPoisoningTests(unittest.TestCase):
    """Regression tests for the structured-dtype schema poisoning that caused
    the fs740/timestamps stream to write 0 rows and take healthy sibling
    streams (pxie5171) down with it on every flush batch."""

    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_poisoned_stream_does_not_discard_sibling_batch(self) -> None:
        # A structured-dtype stream whose schema is an unparseable dtype
        # *string* (the production poison) raises inside the flush loop. It
        # must NOT abort the batch and lose a healthy sibling stream buffered
        # in the same flush interval. Regression for fs740 -> pxie5171
        # collateral loss.
        structured = np.dtype([("timing_metric", "<i4"), ("seconds", "<i4")])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "collateral.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                poison_key = ("fs740", "timestamps")
                healthy_key = ("pxie5171", "waveforms")
                # Poison is inserted FIRST -- the worst case that previously
                # aborted the loop before the healthy stream was reached.
                writer._stream_schema[poison_key] = {  # noqa: SLF001
                    "dtype": str(structured),  # unparseable by np.dtype(...)
                    "shape": (),
                }
                writer._stream_schema[healthy_key] = {  # noqa: SLF001
                    "dtype": "int16",
                    "shape": (2,),
                }
                writer._stream_buffers[poison_key] = {  # noqa: SLF001
                    "data": [b"\x00" * structured.itemsize],
                    "seq": [1],
                    "t0_mono_ns": [10],
                    "t0_wall_ns": [20],
                    "context_id": [-1],
                }
                writer._stream_buffers[healthy_key] = {  # noqa: SLF001
                    "data": [np.array([1, 2], dtype=np.int16).tobytes()],
                    "seq": [1],
                    "t0_mono_ns": [11],
                    "t0_wall_ns": [21],
                    "context_id": [-1],
                }

                writer._write_stream_buffers()  # noqa: SLF001

                # Healthy sibling survived: its rows were written and buffer
                # cleared.
                healthy_ds = writer._stream_datasets[  # noqa: SLF001
                    ("pxie5171", "waveforms", 1)
                ]
                self.assertEqual(healthy_ds["data"].shape[0], 1)
                self.assertEqual(
                    writer._stream_buffers[healthy_key]["data"],
                    [],  # noqa: SLF001
                )
                # Poison stream: no rows, failure counted, buffer dropped (not
                # left to jam the next batch).
                counters = writer._stream_counters[poison_key]  # noqa: SLF001
                self.assertGreaterEqual(counters["write_failures_total"], 1)
                self.assertEqual(counters.get("rows_written_total", 0), 0)
                self.assertEqual(
                    writer._stream_buffers[poison_key]["data"],
                    [],  # noqa: SLF001
                )

    def test_reader_fallback_stores_parseable_structured_dtype(self) -> None:
        # The reader-derived schema fallback must store the real np.dtype
        # object, not str(dtype); for a structured dtype the string form is
        # not round-trippable through np.dtype(...) and would poison the
        # flush path.
        from types import SimpleNamespace

        structured = np.dtype([("timing_metric", "<i4"), ("seconds", "<i4")])
        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(td)
            key = ("fs740", "timestamps")
            reader = SimpleNamespace(layout=SimpleNamespace(dtype=structured, shape=()))
            events = [
                {
                    "seq": 1,
                    "payload": b"\x00" * structured.itemsize,
                    "t0_mono_ns": 0,
                    "t0_wall_ns": 0,
                }
            ]
            writer._append_chunk_ready_events(  # noqa: SLF001
                key=key,
                reader=reader,
                events=events,
                initial_last_seq=0,
                now_mono=0.0,
            )
            stored = writer._stream_schema[key]["dtype"]  # noqa: SLF001
            self.assertIsInstance(stored, np.dtype)
            # str(structured) would raise here; the object form round-trips.
            self.assertEqual(np.dtype(stored), structured)

    def test_config_schema_survives_ring_reattach(self) -> None:
        # The authoritative config-driven schema (a real structured dtype)
        # must NOT be popped when a new ring is attached; dropping it forced
        # the poisoned reader-derived fallback.
        from experiment_control.shm.shm_ring import ShmRingWriter

        structured = np.dtype([("timing_metric", "<i4"), ("seconds", "<i4")])
        name = f"ec_test_reattach_{uuid.uuid4().hex}"
        ring = ShmRingWriter.create(
            name=name,
            dtype=structured,
            shape=(),
            slot_count=4,
            layout_version=3,
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                writer = self._make_writer(td)
                key = ("fs740", "timestamps")
                writer._stream_schema[key] = {  # noqa: SLF001
                    "dtype": structured,
                    "shape": (),
                }
                reader = writer._ensure_chunk_ready_reader(  # noqa: SLF001
                    key=key,
                    device_id="fs740",
                    stream="timestamps",
                    shm_name=name,
                    initial_seq=1,
                )
                self.assertIsNotNone(reader)
                self.assertIn(key, writer._stream_schema)  # noqa: SLF001
                self.assertEqual(
                    writer._stream_schema[key]["dtype"],
                    structured,  # noqa: SLF001
                )
                if reader is not None:
                    reader.close()
        finally:
            ring.close()
            ring.unlink()


class HdfWriterLossAccountingTests(unittest.TestCase):
    """Regression tests for the minimal-diagnostics batch: counters that
    turn previously-silent, zero-trace drops into accounted-for events."""

    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_buffer_discard_on_reattach_is_counted(self) -> None:
        # Unflushed frames discarded when a new ring is attached (driver
        # restart) must be counted, not silently dropped.
        class _StubReader:
            def __init__(self, name: str) -> None:
                self.name = name

            def close(self) -> None:
                pass

        structured = np.dtype([("timing_metric", "<i4")])
        new_name = f"ec_test_reattach_discard_{uuid.uuid4().hex}"
        ring = ShmRingWriter.create(
            name=new_name,
            dtype=structured,
            shape=(),
            slot_count=4,
            layout_version=3,
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                writer = self._make_writer(td)
                key = ("fs740", "timestamps")
                writer._stream_readers[key] = _StubReader("old_ring_name")  # noqa: SLF001
                writer._stream_buffers[key] = {  # noqa: SLF001
                    "data": [b"a", b"b"],
                    "seq": [1, 2],
                    "t0_mono_ns": [0, 0],
                    "t0_wall_ns": [0, 0],
                    "context_id": [-1, -1],
                }

                reader = writer._ensure_chunk_ready_reader(  # noqa: SLF001
                    key=key,
                    device_id="fs740",
                    stream="timestamps",
                    shm_name=new_name,
                    initial_seq=None,
                )
                self.assertIsNotNone(reader)
                counters = writer._stream_counters[key]  # noqa: SLF001
                self.assertEqual(counters["buffer_discarded_total"], 2)
                if reader is not None:
                    reader.close()
        finally:
            ring.close()
            ring.unlink()

    def test_buffer_discard_on_drain_reset_is_counted(self) -> None:
        # Unflushed frames discarded on a drain-failure reset must also be
        # counted.
        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(td)
            key = ("fs740", "timestamps")
            writer._stream_buffers[key] = {  # noqa: SLF001
                "data": [b"a", b"b", b"c"],
                "seq": [1, 2, 3],
                "t0_mono_ns": [0, 0, 0],
                "t0_wall_ns": [0, 0, 0],
                "context_id": [-1, -1, -1],
            }

            writer._reset_stream_runtime_state(key)  # noqa: SLF001

            counters = writer._stream_counters[key]  # noqa: SLF001
            self.assertEqual(counters["buffer_discarded_total"], 3)

    def test_meta_missing_drop_is_counted(self) -> None:
        # A stream buffer with no resolvable dtype/shape (no schema, no
        # reader) is cleared today; the drop must be counted.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "meta_missing.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("cam1", "frames")
                buf = {
                    "data": [b"\x01\x00", b"\x02\x00"],
                    "seq": [1, 2],
                    "t0_mono_ns": [0, 0],
                    "t0_wall_ns": [0, 0],
                    "context_id": [-1, -1],
                }

                writer._write_single_stream_buffer(key, buf)  # noqa: SLF001

                counters = writer._stream_counters[key]  # noqa: SLF001
                self.assertEqual(counters["meta_missing_dropped_total"], 2)
                self.assertEqual(buf["data"], [])

    def test_chunk_parse_failure_is_counted(self) -> None:
        # A malformed chunk_ready descriptor (missing shm_name) must fail
        # to parse loudly, not silently.
        from experiment_control.processes.hdf_writer_topics import (
            _handle_manager_chunk_ready,
        )

        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(td)
            malformed = {"device_id": "fs740", "stream": "timestamps"}

            _handle_manager_chunk_ready(writer, malformed)

            self.assertGreaterEqual(
                writer._error_counts.get("stream.chunk_parse_failed", 0),
                1,  # noqa: SLF001
            )

    def test_gap_after_no_seq_attach_is_counted(self) -> None:
        # A ring attach triggered by a chunk carrying no seq seeds
        # last_seq to the `None` "unset" sentinel. A gap in the first batch
        # of real events after that attach must still be counted -- 0 was
        # previously used as both "unset" and a genuine seq-0 baseline, so
        # `if last_seq and ...` silently skipped this case.
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(td)
            key = ("fs740", "timestamps")
            writer._stream_last_seq[key] = None  # noqa: SLF001 (no-seq attach)
            reader = SimpleNamespace(
                layout=SimpleNamespace(dtype=np.dtype("int16"), shape=(1,))
            )
            events = [
                {"seq": 1, "payload": b"\x00\x00", "t0_mono_ns": 0, "t0_wall_ns": 0},
                {"seq": 3, "payload": b"\x00\x00", "t0_mono_ns": 1, "t0_wall_ns": 1},
            ]

            writer._append_chunk_ready_events(  # noqa: SLF001
                key=key,
                reader=reader,
                events=events,
                initial_last_seq=None,
                now_mono=0.0,
            )

            counters = writer._stream_counters[key]  # noqa: SLF001
            self.assertEqual(counters["seq_gap_total"], 1)

    def test_no_seq_attach_seeds_unset_sentinel(self) -> None:
        # _ensure_chunk_ready_reader's no-initial_seq branch must seed
        # `None`, not 0, so the gap check above actually engages.
        structured = np.dtype([("timing_metric", "<i4")])
        name = f"ec_test_no_seq_attach_{uuid.uuid4().hex}"
        ring = ShmRingWriter.create(
            name=name,
            dtype=structured,
            shape=(),
            slot_count=4,
            layout_version=3,
        )
        try:
            with tempfile.TemporaryDirectory() as td:
                writer = self._make_writer(td)
                key = ("fs740", "timestamps")

                reader = writer._ensure_chunk_ready_reader(  # noqa: SLF001
                    key=key,
                    device_id="fs740",
                    stream="timestamps",
                    shm_name=name,
                    initial_seq=None,
                )
                self.assertIsNotNone(reader)
                self.assertIsNone(writer._stream_last_seq[key])  # noqa: SLF001
                if reader is not None:
                    reader.close()
        finally:
            ring.close()
            ring.unlink()

    def test_writer_process_telemetry_seq_increments(self) -> None:
        # Writer self-telemetry (writing_active) must carry a real,
        # monotone seq so a writer restart mid-run is provable from an
        # acquired file, matching device telemetry's real seq.
        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(td)
            writer._process_id = "hdf_writer_1"  # noqa: SLF001
            published: list[dict] = []

            def _fake_manager_rpc(_ctx, _sock, payload, timeout_ms=0):  # noqa: ARG001
                if payload.get("type") == "manager.events.publish":
                    published.append(payload["payload"])
                return {"ok": True}

            with patch(
                "experiment_control.processes.hdf_writer._manager_rpc",
                side_effect=_fake_manager_rpc,
            ):
                writer._publish_writing_active_telemetry()  # noqa: SLF001
                writer._publish_writing_active_telemetry()  # noqa: SLF001

            self.assertEqual([p["seq"] for p in published], [1, 2])

    def test_payload_size_mismatch_filters_bad_frame_keeps_good_ones(self) -> None:
        # A single wrong-size frame in a batch must not discard the good
        # frames buffered alongside it -- same shape of bug as the
        # structured-dtype schema poisoning, different trigger.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "partial_payload.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("pxie5171", "waveforms")
                writer._stream_schema[key] = {  # noqa: SLF001
                    "dtype": "int16",
                    "shape": (2,),
                }
                good = np.array([1, 2], dtype=np.int16).tobytes()
                bad = b"\x00"  # wrong size
                writer._stream_buffers[key] = {  # noqa: SLF001
                    "data": [good, bad, good],
                    "seq": [1, 2, 3],
                    "t0_mono_ns": [10, 11, 12],
                    "t0_wall_ns": [20, 21, 22],
                    "context_id": [-1, -1, -1],
                }

                writer._write_stream_buffers()  # noqa: SLF001

                ds = writer._stream_datasets[("pxie5171", "waveforms", 1)]  # noqa: SLF001
                self.assertEqual(ds["data"].shape[0], 2)
                self.assertEqual(list(ds["seq"][...]), [1, 3])
                counters = writer._stream_counters[key]  # noqa: SLF001
                self.assertEqual(counters["payload_size_failures_total"], 1)

    def test_telemetry_schema_absent_device_is_counted_and_cached(self) -> None:
        # A device merely absent from the manager's telemetry schema must
        # be counted, not silently skipped forever, and must not re-fire a
        # schema RPC on every flush batch within the negative-cache TTL.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "schema_absent.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )

                call_count = {"n": 0}

                def _fake_schema_rpc(_ctx, _endpoint, timeout_ms=2000):  # noqa: ARG001
                    call_count["n"] += 1
                    return {"devices": []}

                row = {
                    "device_id": "dev-x",
                    "ts": {"t_wall": 0.0, "t_mono": 0.0},
                    "seq": 1,
                    "signals": {},
                }
                with patch.object(
                    hdf_writer_module, "_schema_rpc", side_effect=_fake_schema_rpc
                ):
                    writer._write_buffered_rows_batch([row])  # noqa: SLF001
                    writer._write_buffered_rows_batch([row])  # noqa: SLF001

                    self.assertEqual(call_count["n"], 1)

                    # Force the cache entry to look expired (rather than
                    # sleeping for the real TTL) and confirm the RPC fires
                    # again -- proves the cache actually bounds its
                    # suppression window instead of caching absence forever.
                    writer._telemetry_schema_absent["dev-x"] = (  # noqa: SLF001
                        time.monotonic()
                        - writer._telemetry_schema_absent_ttl_s  # noqa: SLF001
                        - 0.1
                    )
                    writer._write_buffered_rows_batch([row])  # noqa: SLF001

                self.assertEqual(call_count["n"], 2)
                self.assertGreaterEqual(
                    writer._error_counts.get(  # noqa: SLF001
                        "telemetry.skipped_no_schema.dev-x", 0
                    ),
                    3,
                )

    def test_ensure_device_throttles_retries_after_schema_rpc_exception(self) -> None:
        # A persistently failing/timing-out schema RPC (e.g. a struggling
        # manager) must also be throttled -- not just the "RPC succeeded but
        # device absent" path -- otherwise every flush batch keeps hammering
        # an already-struggling manager.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "schema_rpc_failing.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )

                call_count = {"n": 0}

                def _raising_schema_rpc(_ctx, _endpoint, timeout_ms=2000):  # noqa: ARG001
                    call_count["n"] += 1
                    raise TimeoutError("manager unresponsive")

                with patch.object(
                    hdf_writer_module, "_schema_rpc", side_effect=_raising_schema_rpc
                ):
                    ensured_1 = writer._ensure_device("dev-y")  # noqa: SLF001
                    ensured_2 = writer._ensure_device("dev-y")  # noqa: SLF001

                self.assertFalse(ensured_1)
                self.assertFalse(ensured_2)
                self.assertEqual(call_count["n"], 1)
                # An RPC exception is a transient-failure backoff, not a
                # confirmed "device absent from schema" result -- it must
                # land in the short-backoff cache, not the 3s absence TTL
                # cache (conflating the two would throttle a single blip
                # for far longer than necessary; see the dedicated test
                # below for the actual duration difference).
                self.assertIn("dev-y", writer._telemetry_schema_rpc_error)  # noqa: SLF001
                self.assertNotIn("dev-y", writer._telemetry_schema_absent)  # noqa: SLF001

    def test_schema_rpc_exception_backoff_is_much_shorter_than_absence_ttl(
        self,
    ) -> None:
        # A single transient RPC failure must recover fast (the short
        # backoff), not be stuck behind the full confirmed-absence TTL.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "schema_rpc_backoff.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )

                self.assertLess(
                    writer._telemetry_schema_rpc_error_backoff_s,  # noqa: SLF001
                    writer._telemetry_schema_absent_ttl_s,  # noqa: SLF001
                )

                call_count = {"n": 0}

                def _raising_schema_rpc(_ctx, _endpoint, timeout_ms=2000):  # noqa: ARG001
                    call_count["n"] += 1
                    raise TimeoutError("manager unresponsive")

                with patch.object(
                    hdf_writer_module, "_schema_rpc", side_effect=_raising_schema_rpc
                ):
                    writer._ensure_device("dev-z")  # noqa: SLF001
                    self.assertEqual(call_count["n"], 1)

                    # Still well within the short backoff -- no retry yet.
                    writer._ensure_device("dev-z")  # noqa: SLF001
                    self.assertEqual(call_count["n"], 1)

                    # Force the short backoff to look expired (without
                    # waiting for a real sleep) and confirm the RPC retries
                    # promptly, unlike the 3s absence TTL.
                    writer._telemetry_schema_rpc_error["dev-z"] = (  # noqa: SLF001
                        time.monotonic()
                        - writer._telemetry_schema_rpc_error_backoff_s  # noqa: SLF001
                        - 0.01
                    )
                    writer._ensure_device("dev-z")  # noqa: SLF001
                    self.assertEqual(call_count["n"], 2)


class HdfWriterContextResolutionTests(unittest.TestCase):
    @staticmethod
    def _make_writer(out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    @staticmethod
    def _u16_payload(value: int) -> bytes:
        return np.asarray([value], dtype=np.uint16).tobytes()

    @staticmethod
    def _fake_reader() -> object:
        class _Layout:
            dtype = np.dtype("uint16")
            shape = (1,)

        class _Reader:
            layout = _Layout()

        return _Reader()

    def test_exact_seq_context_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_exact.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None,
                    values=None,
                    require_profile=False,
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("trace1", "trace")
                writer._store_context_for_seq(  # noqa: SLF001
                    key=key,
                    seq=5,
                    context_id=42,
                    now_mono=10.0,
                )
                writer._append_chunk_ready_events(  # noqa: SLF001
                    key=key,
                    reader=self._fake_reader(),
                    events=[
                        {
                            "seq": 5,
                            "payload": self._u16_payload(7),
                            "t0_mono_ns": 11,
                            "t0_wall_ns": 12,
                        }
                    ],
                    initial_last_seq=4,
                    now_mono=10.0,
                )
                self.assertEqual(writer._context_resolved_exact, 1)  # noqa: SLF001
                writer._write_stream_buffers()  # noqa: SLF001
                ds = writer._stream_datasets[("trace1", "trace", 1)]["context_id"]  # noqa: SLF001
                self.assertEqual(list(ds[...]), [42])

    def test_batch_range_applies_context_to_every_frame(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))

            class _Reader:
                name = "cntx_batch"

                class layout:  # noqa: N801
                    dtype = np.dtype("uint16")
                    shape = (1,)
                    slot_count = 4

                def read_events(self, last_seq: int) -> list[dict[str, object]]:
                    return [
                        {
                            "seq": seq,
                            "payload": HdfWriterContextResolutionTests._u16_payload(
                                seq
                            ),
                            "t0_mono_ns": 100 + seq,
                            "t0_wall_ns": 200 + seq,
                        }
                        for seq in range(max(1, last_seq + 1), 4)
                    ]

                def close(self) -> None:
                    pass

            with h5py.File(root / "context_batch.h5", "w") as h5:
                measurement_meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=measurement_meta,
                )
                with patch(
                    "experiment_control.processes.hdf_writer.ShmRingReader.attach",
                    return_value=_Reader(),
                ):
                    writer._handle_chunk_ready(  # noqa: SLF001
                        {
                            "version": 2,
                            "device_id": "trace1",
                            "stream": "trace",
                            "shm_name": "cntx_batch",
                            "first_seq": 1,
                            "seq": 3,
                            "batch_count": 3,
                            "context_id": 42,
                            "context_fields": {"scan": 9.0},
                        }
                    )
                writer._write_stream_buffers()  # noqa: SLF001
                datasets = writer._stream_datasets[("trace1", "trace", 1)]  # noqa: SLF001
                self.assertEqual(list(datasets["seq"][:]), [1, 2, 3])
                self.assertEqual(list(datasets["context_id"][:]), [42, 42, 42])

    def test_late_context_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_late.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None,
                    values=None,
                    require_profile=False,
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("trace1", "trace")
                writer._append_chunk_ready_events(  # noqa: SLF001
                    key=key,
                    reader=self._fake_reader(),
                    events=[
                        {
                            "seq": 1,
                            "payload": self._u16_payload(1),
                            "t0_mono_ns": 101,
                            "t0_wall_ns": 102,
                        }
                    ],
                    initial_last_seq=0,
                    now_mono=1.0,
                )
                self.assertEqual(len(writer._stream_pending_by_seq[key]), 1)  # noqa: SLF001
                writer._store_context_for_seq(  # noqa: SLF001
                    key=key,
                    seq=1,
                    context_id=9,
                    now_mono=1.2,
                )
                writer._resolve_pending_stream_event(  # noqa: SLF001
                    key=key,
                    seq=1,
                    context_id=9,
                )
                self.assertEqual(writer._context_late_resolved, 1)  # noqa: SLF001
                writer._write_stream_buffers()  # noqa: SLF001
                ds = writer._stream_datasets[("trace1", "trace", 1)]["context_id"]  # noqa: SLF001
                self.assertEqual(list(ds[...]), [9])

    def test_first_chunk_context_survives_initial_reader_attach(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            writer._context_resolve_ttl_s = 0.01  # noqa: SLF001
            h5_path = root / "context_first_chunk.h5"

            class _Reader:
                name = "cntx_fresh"

                class layout:  # noqa: N801
                    dtype = np.dtype("uint16")
                    shape = (1,)
                    slot_count = 4

                def read_events(self, last_seq: int) -> list[dict[str, object]]:
                    if int(last_seq) >= 1:
                        return []
                    return [
                        {
                            "seq": 1,
                            "payload": HdfWriterContextResolutionTests._u16_payload(1),
                            "t0_mono_ns": 101,
                            "t0_wall_ns": 102,
                        }
                    ]

                def close(self) -> None:
                    pass

            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None,
                    values=None,
                    require_profile=False,
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("trace1", "trace")
                with patch(
                    "experiment_control.processes.hdf_writer.ShmRingReader.attach",
                    return_value=_Reader(),
                ):
                    writer._handle_chunk_ready(  # noqa: SLF001
                        {
                            "device_id": "trace1",
                            "stream": "trace",
                            "shm_name": "cntx_fresh",
                            "seq": 1,
                            "context_id": 0,
                            "context_fields": {"shot": 17, "valid": True},
                        }
                    )
                writer._expire_pending_context(key=key, now_mono=2.0)  # noqa: SLF001
                writer._write_stream_buffers()  # noqa: SLF001
                ds = writer._stream_datasets[("trace1", "trace", 1)]["context_id"]  # noqa: SLF001
                self.assertEqual(list(ds[...]), [0])
                self.assertEqual(writer._context_written_minus1_missing, 0)  # noqa: SLF001
                self.assertEqual(writer._context_resolved_exact, 1)  # noqa: SLF001

    def test_pending_context_ttl_expires_to_minus_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            writer._context_resolve_ttl_s = 0.01  # noqa: SLF001
            h5_path = root / "context_ttl.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None,
                    values=None,
                    require_profile=False,
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("trace1", "trace")
                writer._append_chunk_ready_events(  # noqa: SLF001
                    key=key,
                    reader=self._fake_reader(),
                    events=[
                        {
                            "seq": 1,
                            "payload": self._u16_payload(1),
                            "t0_mono_ns": 101,
                            "t0_wall_ns": 102,
                        }
                    ],
                    initial_last_seq=0,
                    now_mono=1.0,
                )
                writer._expire_pending_context(key=key, now_mono=1.02)  # noqa: SLF001
                self.assertEqual(writer._context_written_minus1_missing, 1)  # noqa: SLF001
                writer._write_stream_buffers()  # noqa: SLF001
                ds = writer._stream_datasets[("trace1", "trace", 1)]["context_id"]  # noqa: SLF001
                self.assertEqual(list(ds[...]), [-1])

    def test_pending_context_overflow_evicts_oldest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            writer._context_pending_max_per_stream = 2  # noqa: SLF001
            h5_path = root / "context_overflow.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None,
                    values=None,
                    require_profile=False,
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("trace1", "trace")
                writer._append_chunk_ready_events(  # noqa: SLF001
                    key=key,
                    reader=self._fake_reader(),
                    events=[
                        {
                            "seq": 1,
                            "payload": self._u16_payload(1),
                            "t0_mono_ns": 101,
                            "t0_wall_ns": 102,
                        },
                        {
                            "seq": 2,
                            "payload": self._u16_payload(2),
                            "t0_mono_ns": 111,
                            "t0_wall_ns": 112,
                        },
                        {
                            "seq": 3,
                            "payload": self._u16_payload(3),
                            "t0_mono_ns": 121,
                            "t0_wall_ns": 122,
                        },
                    ],
                    initial_last_seq=0,
                    now_mono=1.0,
                )
                pending = writer._stream_pending_by_seq[key]  # noqa: SLF001
                self.assertEqual(sorted(pending.keys()), [2, 3])
                self.assertEqual(writer._context_evicted_pending_overflow, 1)  # noqa: SLF001
                self.assertEqual(writer._context_written_minus1_missing, 1)  # noqa: SLF001

    def test_missing_context_does_not_reuse_previous_context(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            writer._context_resolve_ttl_s = 0.01  # noqa: SLF001
            h5_path = root / "context_no_sticky.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None,
                    values=None,
                    require_profile=False,
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                key = ("trace1", "trace")
                writer._store_context_for_seq(  # noqa: SLF001
                    key=key,
                    seq=10,
                    context_id=77,
                    now_mono=1.0,
                )
                writer._append_chunk_ready_events(  # noqa: SLF001
                    key=key,
                    reader=self._fake_reader(),
                    events=[
                        {
                            "seq": 10,
                            "payload": self._u16_payload(10),
                            "t0_mono_ns": 201,
                            "t0_wall_ns": 202,
                        }
                    ],
                    initial_last_seq=9,
                    now_mono=1.0,
                )
                writer._write_stream_buffers()  # noqa: SLF001
                writer._append_chunk_ready_events(  # noqa: SLF001
                    key=key,
                    reader=self._fake_reader(),
                    events=[
                        {
                            "seq": 11,
                            "payload": self._u16_payload(11),
                            "t0_mono_ns": 211,
                            "t0_wall_ns": 212,
                        }
                    ],
                    initial_last_seq=10,
                    now_mono=1.01,
                )
                writer._expire_pending_context(key=key, now_mono=1.03)  # noqa: SLF001
                writer._write_stream_buffers()  # noqa: SLF001
                ds = writer._stream_datasets[("trace1", "trace", 1)]["context_id"]  # noqa: SLF001
                self.assertEqual(list(ds[...]), [77, -1])


class HdfWriterContextColumnTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def _configure_writer(self, writer: HdfWriter, h5: h5py.File) -> None:
        meta = writer._build_measurement_metadata(  # noqa: SLF001
            profile_id=None, values=None, require_profile=False
        )
        writer._configure_active_file(  # noqa: SLF001
            h5,
            write_every_s=1.0,
            load_manager_state=False,
            measurement_meta=meta,
        )

    def test_bool_context_column_uses_uint8_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "bool_context.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure_writer(writer, h5)
                writer._init_context_columns_from_spec(  # noqa: SLF001
                    {"flag": "bool"},
                    source="explicit",
                )
                ds = writer._context_columns_datasets["flag"]  # noqa: SLF001
                self.assertEqual(ds.dtype, np.dtype("uint8"))
                self.assertEqual(_as_text(ds.attrs["dtype"]), "bool")
                self.assertEqual(int(ds.attrs["missing"]), 255)

    def test_infer_bool_context_column_as_bool(self) -> None:
        writer = self._make_writer("data")
        spec = writer._infer_context_columns_from_fields({"flag": True})  # noqa: SLF001
        self.assertEqual(spec, {"flag": "bool"})

    def test_coerce_bool_context_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "bool_context_coerce.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure_writer(writer, h5)
                writer._init_context_columns_from_spec(  # noqa: SLF001
                    {"flag": "bool"},
                    source="explicit",
                )
                self.assertEqual(int(writer._coerce_context_value("flag", True)), 1)  # noqa: SLF001
                self.assertEqual(int(writer._coerce_context_value("flag", False)), 0)  # noqa: SLF001
                self.assertEqual(int(writer._coerce_context_value("flag", None)), 255)  # noqa: SLF001

    def test_context_columns_from_lifecycle_backfill_existing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_lifecycle_backfill.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure_writer(writer, h5)
                writer._write_context_rows_batch(  # noqa: SLF001
                    [
                        {
                            "context_id": 1,
                            "fields": {"freq_step_index": 3, "extra": 10},
                            "ts_wall_ns": 11,
                            "ts_mono_ns": 12,
                        }
                    ]
                )
                self.assertFalse(writer._context_columns_ready)  # noqa: SLF001

                writer._handle_sequencer_lifecycle_locked(  # noqa: SLF001
                    {
                        "event": "load_ok",
                        "ok": True,
                        "payload": {"context_columns": {"freq_step_index": "int64"}},
                        "ts": {"t_wall": 1.0, "t_mono": 2.0},
                    }
                )

                ds = h5["context_table/columns/freq_step_index"]
                self.assertEqual(ds.dtype, np.dtype("int64"))
                self.assertEqual(list(ds[...]), [3])
                self.assertEqual(_as_text(ds.attrs["dtype"]), "int64")
                self.assertEqual(
                    _as_text(h5["context_table/columns"].attrs["source"]), "explicit"
                )
                self.assertEqual(
                    json.loads(
                        _as_text(
                            h5["context_table"].attrs["unprojected_context_fields_json"]
                        )
                    ),
                    ["extra"],
                )

    def test_context_columns_status_fallback_uses_loaded_schema(self) -> None:
        def fake_rpc(*args: object, **kwargs: object) -> dict[str, object]:
            return {
                "ok": True,
                "result": {
                    "loaded": True,
                    "context_columns": {"freq_step_index": "int64"},
                },
            }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_status_fallback.h5"
            with patch.object(hdf_writer_module, "_manager_rpc", fake_rpc):
                with h5py.File(h5_path, "w") as h5:
                    self._configure_writer(writer, h5)
                    writer._write_context_rows_batch(  # noqa: SLF001
                        [
                            {
                                "context_id": 1,
                                "fields": {"freq_step_index": 4},
                                "ts_wall_ns": 11,
                                "ts_mono_ns": 12,
                            }
                        ]
                    )

                    ds = h5["context_table/columns/freq_step_index"]
                    self.assertEqual(ds.dtype, np.dtype("int64"))
                    self.assertEqual(list(ds[...]), [4])
                    self.assertEqual(
                        _as_text(h5["context_table/columns"].attrs["source"]),
                        "explicit",
                    )

    def test_context_columns_do_not_auto_infer_before_sequence_loaded(self) -> None:
        def fake_rpc(*args: object, **kwargs: object) -> dict[str, object]:
            return {"ok": True, "result": {"loaded": False}}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_no_sequence.h5"
            with patch.object(hdf_writer_module, "_manager_rpc", fake_rpc):
                with h5py.File(h5_path, "w") as h5:
                    self._configure_writer(writer, h5)
                    writer._write_context_rows_batch(  # noqa: SLF001
                        [
                            {
                                "context_id": 1,
                                "fields": {"freq_step_index": 4},
                                "ts_wall_ns": 11,
                                "ts_mono_ns": 12,
                            }
                        ]
                    )

                    self.assertIn("data", h5["context_table"])
                    self.assertNotIn("columns", h5["context_table"])

    def test_context_columns_auto_infer_when_loaded_sequence_has_no_spec(self) -> None:
        def fake_rpc(*args: object, **kwargs: object) -> dict[str, object]:
            return {"ok": True, "result": {"loaded": True, "context_columns": None}}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_auto_no_spec.h5"
            with patch.object(hdf_writer_module, "_manager_rpc", fake_rpc):
                with h5py.File(h5_path, "w") as h5:
                    self._configure_writer(writer, h5)
                    writer._write_context_rows_batch(  # noqa: SLF001
                        [
                            {
                                "context_id": 1,
                                "fields": {"freq_step_index": 4},
                                "ts_wall_ns": 11,
                                "ts_mono_ns": 12,
                            }
                        ]
                    )

                    ds = h5["context_table/columns/freq_step_index"]
                    self.assertEqual(ds.dtype, np.dtype("float64"))
                    self.assertEqual(list(ds[...]), [4.0])
                    self.assertEqual(
                        _as_text(h5["context_table/columns"].attrs["source"]), "auto"
                    )


    def _write_run_contexts(self, writer: HdfWriter) -> None:
        writer._write_context_rows_batch(  # noqa: SLF001
            [
                {
                    "context_id": cid,
                    "fields": {
                        "freq_hz": 1.5 * cid,
                        "step": cid,
                        "flag": bool(cid % 2),
                        "label": "x",
                        "sequencer_run_id": run_id,
                    },
                    "ts_wall_ns": 11,
                    "ts_mono_ns": 12,
                }
                for cid, run_id in ((0, 1), (1, 1), (2, 2))
            ]
        )

    def _assert_run_id_column_matches_fields_json(self, h5: h5py.File) -> None:
        ds = h5["context_table/columns/sequencer_run_id"]
        self.assertEqual(ds.dtype, np.dtype("int64"))
        self.assertEqual(_as_text(ds.attrs["dtype"]), "int64")
        from_json = [
            json.loads(_as_text(row["fields_json"]))["sequencer_run_id"]
            for row in h5["context_table/data"][...]
        ]
        self.assertEqual(from_json, [1, 1, 2])
        self.assertEqual(list(ds[...]), from_json)

    def test_infer_context_columns_types_run_id_as_int64(self) -> None:
        writer = self._make_writer("data")
        spec = writer._infer_context_columns_from_fields(  # noqa: SLF001
            {"freq_hz": 1.0, "step": 3, "flag": True, "label": "x", "sequencer_run_id": 1}
        )
        self.assertEqual(
            spec,
            {
                "freq_hz": "float64",
                "step": "float64",
                "flag": "bool",
                "sequencer_run_id": "int64",
            },
        )

    def test_auto_inferred_columns_include_run_id_without_explicit_schema(self) -> None:
        def fake_rpc(*args: object, **kwargs: object) -> dict[str, object]:
            return {"ok": True, "result": {"loaded": True, "context_columns": None}}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_auto_run_id.h5"
            with patch.object(hdf_writer_module, "_manager_rpc", fake_rpc):
                with h5py.File(h5_path, "w") as h5:
                    self._configure_writer(writer, h5)
                    self._write_run_contexts(writer)

                    columns = h5["context_table/columns"]
                    self.assertEqual(_as_text(columns.attrs["source"]), "auto")
                    self.assertEqual(
                        sorted(columns), ["flag", "freq_hz", "sequencer_run_id", "step"]
                    )
                    self.assertEqual(columns["freq_hz"].dtype, np.dtype("float64"))
                    self.assertEqual(columns["step"].dtype, np.dtype("float64"))
                    self.assertEqual(list(columns["step"][...]), [0.0, 1.0, 2.0])
                    self.assertEqual(columns["flag"].dtype, np.dtype("uint8"))
                    self._assert_run_id_column_matches_fields_json(h5)

    def test_explicit_effective_schema_projects_run_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "context_explicit_run_id.h5"
            with h5py.File(h5_path, "w") as h5:
                self._configure_writer(writer, h5)
                writer._handle_sequencer_lifecycle_locked(  # noqa: SLF001
                    {
                        "event": "start",
                        "ok": True,
                        "payload": {
                            "run_id": 1,
                            "context_columns": {
                                "step": "int64",
                                "sequencer_run_id": "int64",
                            },
                        },
                        "ts": {"t_wall": 1.0, "t_mono": 2.0},
                    }
                )
                self._write_run_contexts(writer)

                columns = h5["context_table/columns"]
                self.assertEqual(_as_text(columns.attrs["source"]), "explicit")
                self.assertEqual(sorted(columns), ["sequencer_run_id", "step"])
                self.assertEqual(list(columns["step"][...]), [0, 1, 2])
                self._assert_run_id_column_matches_fields_json(h5)

class HdfWriterCompressionTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_telemetry_dataset_uses_lzf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "telemetry_compression.h5"
            with h5py.File(h5_path, "w") as h5:
                telemetry_group = h5.require_group("telemetry")
                ds = _create_device_dataset(
                    telemetry_group,
                    "dev1",
                    ["signal_a"],
                    ["float64"],
                    [""],
                )
                self.assertEqual(ds.compression, "lzf")
                self.assertEqual(ds.chunks, (64,))

    def test_telemetry_dataset_has_t_wall_recv_column(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            h5_path = Path(td) / "recv_column.h5"
            with h5py.File(h5_path, "w") as h5:
                telemetry_group = h5.require_group("telemetry")
                ds = _create_device_dataset(
                    telemetry_group,
                    "dev1",
                    ["signal_a"],
                    ["float64"],
                    [""],
                )
                names = ds.dtype.names
                assert names is not None
                self.assertIn("t_wall_recv", names)
                # Grouped with the other timestamps, ahead of seq + signals.
                self.assertEqual(names[:4], ("t_wall", "t_mono", "t_wall_recv", "seq"))

    def test_telemetry_t_wall_recv_written_and_nan_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "recv_write.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                with writer._h5_lock:  # noqa: SLF001
                    writer._configure_active_file(  # noqa: SLF001
                        h5,
                        write_every_s=1.0,
                        load_manager_state=False,
                        measurement_meta=meta,
                    )
                    # Inject a device dataset + map entry so _ensure_device
                    # short-circuits (no schema RPC needed).
                    assert writer._telemetry_group is not None  # noqa: SLF001
                    ds = _create_device_dataset(
                        writer._telemetry_group,  # noqa: SLF001
                        "dev1",
                        ["signal_a"],
                        ["float64"],
                        [""],
                    )
                    writer._datasets["dev1"] = ds  # noqa: SLF001
                    writer._device_map["dev1"] = {  # noqa: SLF001
                        "signals": ["signal_a"],
                        "dtypes": ["float64"],
                    }
                    writer._write_buffered_rows_batch(  # noqa: SLF001
                        [
                            {
                                "device_id": "dev1",
                                "seq": 0,
                                "ts": {
                                    "t_wall": 100.0,
                                    "t_mono": 5.0,
                                    "t_wall_recv": 100.25,
                                },
                                "signals": {"signal_a": {"value": 1.0}},
                            },
                            {
                                "device_id": "dev1",
                                "seq": 1,
                                # No t_wall_recv (e.g. an older manager).
                                "ts": {"t_wall": 101.0, "t_mono": 6.0},
                                "signals": {"signal_a": {"value": 2.0}},
                            },
                        ]
                    )

                self.assertEqual(int(ds.shape[0]), 2)
                self.assertAlmostEqual(float(ds[0]["t_wall_recv"]), 100.25)
                self.assertAlmostEqual(float(ds[0]["t_wall"]), 100.0)
                self.assertTrue(np.isnan(float(ds[1]["t_wall_recv"])))

    def test_stream_data_dataset_uses_lzf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "stream_compression.h5"
            with h5py.File(h5_path, "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                datasets = writer._ensure_stream_dataset(  # noqa: SLF001
                    "cam1",
                    "frames",
                    "uint16",
                    (2,),
                    session=1,
                )
                self.assertEqual(datasets["data"].compression, "lzf")

    def test_stream_chunk_follows_frame_size(self) -> None:
        cases = [
            ("float64", (), 64),  # small frames: the maximum
            ("int16", (6, 4096), 20),
            ("int16", (6, 40_960), 2),
            ("int16", (6, 204_800), 1),  # one frame is over the target
            ("float64", (0,), 64),
        ]
        for dtype, shape, frames in cases:
            with self.subTest(shape=shape):
                self.assertEqual(stream_chunk_frames(np.dtype(dtype), shape), frames)

    def test_stream_dataset_chunks_only_data_by_frame_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            writer = self._make_writer(td)
            with h5py.File(Path(td) / "stream_chunks.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                datasets = writer._ensure_stream_dataset(  # noqa: SLF001
                    "pxie", "waveforms", "int16", (6, 204_800), session=1
                )
                self.assertEqual(datasets["data"].chunks, (1, 6, 204_800))
                self.assertEqual(datasets["seq"].chunks, (64,))


class HdfWriterFixedLengthStringTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_str_length_for(self) -> None:
        self.assertEqual(str_length_for("str"), DEFAULT_STR_LEN)
        self.assertEqual(str_length_for("str:16"), 16)
        self.assertIsNone(str_length_for("float64"))
        self.assertIsNone(str_length_for("int32"))
        with self.assertRaises(ValueError):
            str_length_for("str:0")
        with self.assertRaises(ValueError):
            str_length_for("str:abc")

    def test_dtype_for_str_is_fixed_length_bytes(self) -> None:
        dt = _dtype_for("str:16")
        self.assertEqual(dt.kind, "S")
        self.assertEqual(dt.itemsize, 16)
        self.assertEqual(_dtype_for("str").itemsize, DEFAULT_STR_LEN)

    def test_convert_value_encodes_and_truncates_utf8(self) -> None:
        # ASCII within bound: exact bytes.
        self.assertEqual(_convert_value("SETTLED", "str:16"), b"SETTLED")
        # None -> empty.
        self.assertEqual(_convert_value(None, "str:16"), b"")
        # Overlong is truncated to N bytes.
        self.assertEqual(len(_convert_value("A" * 40, "str:16")), 16)
        # Non-ASCII does not raise and stays valid UTF-8 after truncation.
        out = _convert_value("café-ünîcodé-tail", "str:8")
        self.assertIsInstance(out, bytes)
        self.assertLessEqual(len(out), 8)
        out.decode("utf-8")  # must not raise

    def test_string_signal_roundtrip_with_shuffle_and_lzf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "strsig.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                with writer._h5_lock:  # noqa: SLF001
                    writer._configure_active_file(  # noqa: SLF001
                        h5,
                        write_every_s=1.0,
                        load_manager_state=False,
                        measurement_meta=meta,
                    )
                    assert writer._telemetry_group is not None  # noqa: SLF001
                    ds = _create_device_dataset(
                        writer._telemetry_group,  # noqa: SLF001
                        "wm1",
                        ["switch_state"],
                        ["str:16"],
                        [""],
                    )
                    writer._datasets["wm1"] = ds  # noqa: SLF001
                    writer._device_map["wm1"] = {  # noqa: SLF001
                        "signals": ["switch_state"],
                        "dtypes": ["str:16"],
                    }
                    # Fixed-length string field keeps the compound filterable.
                    self.assertEqual(ds.compression, "lzf")
                    self.assertTrue(ds.shuffle)
                    self.assertEqual(ds.dtype["switch_state"].kind, "S")
                    writer._write_buffered_rows_batch(  # noqa: SLF001
                        [
                            {
                                "device_id": "wm1",
                                "seq": 0,
                                "ts": {"t_wall": 1.0, "t_mono": 1.0},
                                "signals": {"switch_state": {"value": "SETTLED"}},
                            },
                            {
                                "device_id": "wm1",
                                "seq": 1,
                                "ts": {"t_wall": 2.0, "t_mono": 2.0},
                                "signals": {
                                    "switch_state": {
                                        "value": "INVERSE_SAWTOOTH_TOO_LONG"
                                    }
                                },
                            },
                        ]
                    )
                self.assertEqual(int(ds.shape[0]), 2)
                self.assertEqual(
                    bytes(ds[0]["switch_state"]).decode("utf-8"), "SETTLED"
                )
                # Overlong value truncated to 16 bytes.
                self.assertEqual(
                    bytes(ds[1]["switch_state"]).decode("utf-8"), "INVERSE_SAWTOOTH"
                )


class HdfWriterMetadataConsolidationTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_configure_active_file_merges_stream_output_attrs_with_stream_metadata(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))

            config_payload = {
                "device_id": "trace1",
                "source_kind": "local",
                "is_remote": False,
                "yaml_text": None,
                "device_metadata": {"device_type": "dummy_trace"},
                "stream_metadata": {
                    "trace": {"from_config": "cfg", "shared": "config"}
                },
                "stream_calls": [
                    {
                        "method": "acquire_trace",
                        "outputs": [
                            {
                                "stream": "trace",
                                "dtype": "float64",
                                "shape": [8],
                                "units": "V",
                                "description": "trace samples",
                                "attrs": {"from_call": "call", "shared": "call"},
                            }
                        ],
                    }
                ],
            }

            writer._fetch_schema_with_backoff = (  # type: ignore[method-assign]  # noqa: SLF001
                lambda timeout_s=5.0: {"devices": []}
            )
            writer._fetch_config_with_backoff = (  # type: ignore[method-assign]  # noqa: SLF001
                lambda timeout_s=5.0: [config_payload]
            )

            import experiment_control.processes.hdf_writer as hw

            calls: list[tuple[str, str]] = []

            def _fake_call(
                *, device_id: str, action: str, timeout_ms: int = 1200
            ) -> object:
                _ = timeout_ms
                calls.append((device_id, action))
                return hw._OptionalDeviceActionResult(ok=True)  # noqa: SLF001

            writer._call_optional_device_action_result = _fake_call  # type: ignore[method-assign]  # noqa: SLF001

            h5_path = root / "runtime_meta_merge.h5"
            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=True,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )

                pending = writer._pending_stream_metadata.get(("trace1", "trace"))  # noqa: SLF001
                self.assertIsInstance(pending, dict)
                assert isinstance(pending, dict)
                self.assertEqual(pending.get("from_config"), "cfg")
                self.assertEqual(pending.get("from_call"), "call")
                self.assertEqual(pending.get("units"), "V")
                self.assertEqual(pending.get("description"), "trace samples")
                self.assertEqual(pending.get("shared"), "config")
                self.assertNotIn("from_driver", pending)

            self.assertNotIn(("trace1", "collect_run_metadata"), calls)
            self.assertNotIn(("trace1", "device_metadata"), calls)
            self.assertNotIn(("trace1", "stream_metadata"), calls)

    def test_configure_active_file_collects_local_and_federated_run_metadata(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))

            local_cfg = {
                "device_id": "trace1",
                "source_kind": "local",
                "is_remote": False,
                "yaml_text": None,
                "device_metadata": {"device_type": "dummy_trace"},
                "stream_metadata": {},
                "stream_calls": [],
                "run_meta_calls": [{"method": "get_config_snapshot"}],
            }
            remote_cfg = {
                "device_id": "remote_trace",
                "source_kind": "federated",
                "is_remote": True,
                "yaml_text": None,
                "device_metadata": {"device_type": "dummy_trace"},
                "stream_metadata": {},
                "stream_calls": [],
                "run_meta_calls": [{"method": "get_config_snapshot"}],
            }
            writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[method-assign]  # noqa: SLF001
                "trace1": {
                    "device_id": "trace1",
                    "registered": True,
                    "rpc_endpoint": "inproc://trace1",
                    "liveness": "ONLINE",
                    "device_reachable": True,
                    "driver_process": {"state": "RUNNING"},
                    "effective_rpc_timeout_ms": 1000,
                    "source_kind": "local",
                    "is_remote": False,
                },
                "remote_trace": {
                    "device_id": "remote_trace",
                    "registered": True,
                    "rpc_endpoint": "tcp://peer:6000",
                    "liveness": "ONLINE",
                    "device_reachable": True,
                    "driver_process": {"state": "FEDERATED"},
                    "effective_rpc_timeout_ms": 4000,
                    "source_kind": "federated",
                    "is_remote": True,
                },
            }

            writer._fetch_schema_with_backoff = (  # type: ignore[method-assign]  # noqa: SLF001
                lambda timeout_s=5.0: {"devices": []}
            )
            writer._fetch_config_with_backoff = (  # type: ignore[method-assign]  # noqa: SLF001
                lambda timeout_s=5.0: [local_cfg, remote_cfg]
            )

            import experiment_control.processes.hdf_writer as hw

            calls: list[tuple[str, str, int]] = []

            def _fake_call(
                *, device_id: str, action: str, timeout_ms: int = 1200
            ) -> object:
                calls.append((device_id, action, timeout_ms))
                return hw._OptionalDeviceActionResult(  # noqa: SLF001
                    ok=True,
                    result={"device": device_id},
                )

            writer._call_optional_device_action_result = _fake_call  # type: ignore[method-assign]  # noqa: SLF001

            h5_path = root / "run_meta_on_configure.h5"
            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=True,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )

                run_meta_group = h5.get("run_metadata")
                self.assertIsNotNone(run_meta_group)
                assert run_meta_group is not None
                ds = run_meta_group["trace1"]["json"]
                payload = json.loads(_as_text(ds[()]))
                self.assertEqual(payload.get("device"), "trace1")
                remote_payload = json.loads(
                    _as_text(run_meta_group["remote_trace"]["json"][()])
                )
                self.assertEqual(remote_payload.get("device"), "remote_trace")

            self.assertIn(("trace1", "collect_run_metadata", 1250), calls)
            self.assertIn(("remote_trace", "collect_run_metadata", 4250), calls)


class HdfWriterDeviceMetadataStorageTests(unittest.TestCase):
    def _make_writer(self, out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65531",
            manager_pub="tcp://127.0.0.1:65532",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_handle_device_config_writes_metadata_json_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "device_metadata_write.h5"

            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                writer._handle_device_config(  # noqa: SLF001
                    {
                        "device_id": "trace1",
                        "yaml_text": "version: 1\n",
                        "device_metadata": {
                            "device_type": "dummy_trace",
                            "location": "rack_a",
                        },
                        "stream_metadata": {
                            "trace": {"scale": 2.0, "units": "V"},
                        },
                        "stream_calls": [
                            {
                                "method": "acquire_trace",
                                "outputs": [
                                    {
                                        "stream": "trace",
                                        "dtype": "float64",
                                        "shape": [8],
                                    }
                                ],
                            }
                        ],
                        "run_meta_calls": [
                            {
                                "method": "read_gain",
                                "kwargs": {},
                                "outputs": [
                                    {
                                        "key": "adc_gain",
                                        "kind": "scalar",
                                        "dtype": "float64",
                                        "units": "V/V",
                                    }
                                ],
                            }
                        ],
                    }
                )
                device_ds = h5["config"]["trace1"]["device_metadata_json"]
                stream_ds = h5["config"]["trace1"]["stream_metadata_json"]
                run_meta_ds = h5["config"]["trace1"]["run_meta_calls_json"]
                device_payload = json.loads(_as_text(device_ds[()]))
                stream_payload = json.loads(_as_text(stream_ds[()]))
                run_meta_payload = json.loads(_as_text(run_meta_ds[()]))
                self.assertEqual(device_payload.get("device_type"), "dummy_trace")
                self.assertEqual(device_payload.get("location"), "rack_a")
                self.assertEqual(stream_payload.get("trace", {}).get("scale"), 2.0)
                self.assertEqual(stream_payload.get("trace", {}).get("units"), "V")
                self.assertEqual(len(run_meta_payload), 1)
                self.assertEqual(run_meta_payload[0].get("method"), "read_gain")

    def test_device_metadata_json_updates_on_subsequent_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "device_metadata_update.h5"

            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                writer._handle_device_config(  # noqa: SLF001
                    {
                        "device_id": "trace1",
                        "yaml_text": "version: 1\n",
                        "device_metadata": {"location": "rack_a"},
                        "stream_metadata": {},
                        "stream_calls": [],
                    }
                )
                writer._handle_device_config(  # noqa: SLF001
                    {
                        "device_id": "trace1",
                        "yaml_text": "version: 1\n",
                        "device_metadata": {"location": "rack_b", "serial": "SN-42"},
                        "stream_metadata": {},
                        "stream_calls": [],
                    }
                )
                ds = h5["config"]["trace1"]["device_metadata_json"]
                payload = json.loads(_as_text(ds[()]))
                self.assertEqual(payload.get("location"), "rack_b")
                self.assertEqual(payload.get("serial"), "SN-42")

    def test_stream_metadata_json_updates_on_subsequent_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "stream_metadata_update.h5"

            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                writer._handle_device_config(  # noqa: SLF001
                    {
                        "device_id": "trace1",
                        "yaml_text": "version: 1\n",
                        "device_metadata": {"location": "rack_a"},
                        "stream_metadata": {"trace": {"scale": 1.0, "units": "V"}},
                        "stream_calls": [],
                        "run_meta_calls": [{"method": "read_gain"}],
                    }
                )
                writer._handle_device_config(  # noqa: SLF001
                    {
                        "device_id": "trace1",
                        "yaml_text": "version: 1\n",
                        "device_metadata": {"location": "rack_a"},
                        "stream_metadata": {"trace": {"scale": 2.0, "units": "counts"}},
                        "stream_calls": [],
                        "run_meta_calls": [{"method": "read_offset"}],
                    }
                )
                stream_ds = h5["config"]["trace1"]["stream_metadata_json"]
                run_meta_ds = h5["config"]["trace1"]["run_meta_calls_json"]
                stream_payload = json.loads(_as_text(stream_ds[()]))
                run_meta_payload = json.loads(_as_text(run_meta_ds[()]))
                self.assertEqual(stream_payload.get("trace", {}).get("scale"), 2.0)
                self.assertEqual(stream_payload.get("trace", {}).get("units"), "counts")
                self.assertEqual(len(run_meta_payload), 1)
                self.assertEqual(run_meta_payload[0].get("method"), "read_offset")

    def test_metadata_json_snapshots_default_to_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            h5_path = root / "device_metadata_default.h5"

            with h5py.File(h5_path, "w") as h5:
                writer._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=writer._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None,
                        values=None,
                        require_profile=False,
                    ),
                )
                writer._handle_device_config(  # noqa: SLF001
                    {
                        "device_id": "trace1",
                        "yaml_text": "version: 1\n",
                        "device_metadata": "not-a-dict",
                        "stream_metadata": "not-a-dict",
                        "stream_calls": [],
                        "run_meta_calls": "not-a-list",
                    }
                )
                device_ds = h5["config"]["trace1"]["device_metadata_json"]
                stream_ds = h5["config"]["trace1"]["stream_metadata_json"]
                run_meta_ds = h5["config"]["trace1"]["run_meta_calls_json"]
                device_payload = json.loads(_as_text(device_ds[()]))
                stream_payload = json.loads(_as_text(stream_ds[()]))
                run_meta_payload = json.loads(_as_text(run_meta_ds[()]))
                self.assertEqual(device_payload, {})
                self.assertEqual(stream_payload, {})
                self.assertEqual(run_meta_payload, [])


def _make_bg_test_writer() -> HdfWriter:
    """Build a writer just complete enough to exercise the bg flush thread."""
    return HdfWriter(
        out_dir="data",
        filename=None,
        manager_rpc="tcp://127.0.0.1:65541",
        manager_pub="tcp://127.0.0.1:65542",
        rpc_timeout_ms=2000,
        timezone="America/Chicago",
        rcvhwm=1000,
        write_every_s=1.0,
        buffer_max_messages=1000,
        flush_every_n=10,
        flush_every_s=1.0,
        disabled_devices=[],
        bg_join_timeout_s=0.5,
    )


def _spawn_bg_thread(writer: HdfWriter) -> threading.Thread:
    writer._start_bg_thread()  # noqa: SLF001
    assert writer._bg_thread is not None  # noqa: SLF001
    return writer._bg_thread  # noqa: SLF001


def _wait_for(predicate, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class HdfWriterBgFlushThreadTests(unittest.TestCase):
    def test_flush_batch_dispatch_failure_keeps_thread_alive(self) -> None:
        """A failing _handle_flush_batch is logged + dropped without killing
        the thread or setting the watchdog flag. Production policy: a
        single batch failure is recoverable; only fatal/escaped exceptions
        stop the process."""
        writer = _make_bg_test_writer()

        calls: list[int] = []

        def boom(_batch: _FlushBatch) -> None:
            calls.append(len(calls))
            raise RuntimeError("simulated write failure")

        writer._handle_flush_batch = boom  # type: ignore[assignment]  # noqa: SLF001
        thread = _spawn_bg_thread(writer)
        try:
            writer._bg_queue.put(_FlushBatch())  # noqa: SLF001
            writer._bg_queue.put(_FlushBatch())  # noqa: SLF001
            self.assertTrue(_wait_for(lambda: len(calls) >= 2))
            self.assertFalse(writer._bg_thread_dead)  # noqa: SLF001
            self.assertFalse(writer._stop_evt.is_set())  # noqa: SLF001
            self.assertEqual(
                writer._error_counts.get("bg._FlushBatch.failed"),  # noqa: SLF001
                2,
            )
        finally:
            writer._stop_evt.set()  # noqa: SLF001
            writer._bg_queue.put(_BG_SENTINEL)  # noqa: SLF001
            thread.join(timeout=1.0)
            self.assertFalse(thread.is_alive())

    def test_fatal_bg_thread_exception_sets_watchdog_and_stops(self) -> None:
        """A bare exception escaping the outer queue.get loop is fatal —
        the thread sets _bg_thread_dead, _stop_evt, exits cleanly. The
        main run loop's watchdog check in turn breaks the run loop."""
        writer = _make_bg_test_writer()

        # Replace the queue with a sentinel that raises on the first .get()
        # call, simulating an unhandled error escaping the inner try/except.
        class BoomQueue:
            def get(self, *args, **kwargs):
                raise RuntimeError("simulated queue.get failure")

        writer._bg_queue = BoomQueue()  # type: ignore[assignment]  # noqa: SLF001
        thread = _spawn_bg_thread(writer)
        try:
            thread.join(timeout=1.0)
            self.assertFalse(thread.is_alive())
            self.assertTrue(writer._bg_thread_dead)  # noqa: SLF001
            self.assertTrue(writer._stop_evt.is_set())  # noqa: SLF001
            self.assertEqual(
                writer._error_counts.get("bg_thread_fatal"),
                1,  # noqa: SLF001
            )
            self.assertIsNotNone(writer._last_exception)  # noqa: SLF001
        finally:
            writer._stop_evt.set()  # noqa: SLF001

    def test_shutdown_sentinel_drains_queue_cleanly(self) -> None:
        """Sentinel posted to the queue makes the bg thread exit
        immediately even if real batches remain queued behind it."""
        writer = _make_bg_test_writer()

        handled: list[_FlushBatch] = []

        def record(batch: _FlushBatch) -> None:
            handled.append(batch)

        writer._handle_flush_batch = record  # type: ignore[assignment]  # noqa: SLF001
        thread = _spawn_bg_thread(writer)
        try:
            first = _FlushBatch()
            writer._bg_queue.put(first)  # noqa: SLF001
            writer._bg_queue.put(_BG_SENTINEL)  # noqa: SLF001
            writer._bg_queue.put(_FlushBatch())  # noqa: SLF001 — should NOT be processed
            thread.join(timeout=1.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(handled, [first])
        finally:
            writer._stop_evt.set()  # noqa: SLF001


class HdfWriterFlushBatchOverflowTests(unittest.TestCase):
    """Regression coverage for `_enqueue_flush_batch` overflow handling.

    The writer is now **non-dropping**: when the bg queue is full,
    `_enqueue_flush_batch` leaves all data in the in-memory reservoirs and
    returns False, regardless of `force_flush`. It bumps the *deferred*
    counter (never the dropped counter) and publishes a rate-limited
    `hdf.flush_batch_deferred` event. Nothing is discarded — the reservoir
    is drained on the next successful enqueue.
    """

    def _make_writer(self) -> HdfWriter:
        return HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65551",
            manager_pub="tcp://127.0.0.1:65552",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def _shrink_bg_queue(self, writer: HdfWriter) -> None:
        # Replace the bounded bg queue with a tiny one so the second
        # put_nowait raises queue.Full deterministically. Cast away the
        # typing on the protected attribute the way the existing bg-thread
        # tests do.
        writer._bg_queue = queue.Queue(maxsize=1)  # type: ignore[assignment]  # noqa: SLF001

    @staticmethod
    def _seed_buf_with_row(writer: HdfWriter, row: dict) -> None:
        # The writer's `_buf` is only allocated inside run(); for these tests
        # we just need a non-empty drain buffer so the snapshot has data we
        # can assert is lost on overflow.
        writer._buf = deque([row])  # noqa: SLF001

    def test_overflow_defers_batch_without_dropping_even_on_force_flush(self) -> None:
        writer = self._make_writer()
        self._shrink_bg_queue(writer)
        published: list[tuple[str, dict]] = []

        def fake_publish(*, topic, payload, **_kw) -> bool:
            published.append((topic, dict(payload)))
            return True

        writer._publish_process_event = fake_publish  # type: ignore[method-assign]  # noqa: SLF001

        # Fill the queue with a first batch (this one fits).
        self._seed_buf_with_row(writer, {"device_id": "dev1", "v": 1})
        self.assertTrue(writer._enqueue_flush_batch(force_flush=True))  # noqa: SLF001
        self.assertEqual(writer._bg_queue.qsize(), 1)  # noqa: SLF001

        # Second batch: snapshot has real data, queue is full. Non-dropping:
        # even with force_flush=True the data stays in the reservoir.
        self._seed_buf_with_row(writer, {"device_id": "dev1", "v": 2})
        result = writer._enqueue_flush_batch(force_flush=True)  # noqa: SLF001

        self.assertFalse(result)
        # Deferred, never dropped.
        self.assertEqual(writer._deferred_flush_batches, 1)  # noqa: SLF001
        self.assertEqual(writer._dropped_flush_batches, 0)  # noqa: SLF001
        self.assertEqual(
            writer._error_counts.get("bg.flush_batch.deferred"),
            1,  # noqa: SLF001
        )
        self.assertIsNone(
            writer._error_counts.get("bg.flush_batch.dropped")  # noqa: SLF001
        )

        # The reservoir is PRESERVED (not discarded): `_buf` still holds v=2.
        self.assertEqual(len(writer._buf or []), 1)  # noqa: SLF001
        self.assertEqual(list(writer._buf or [])[0].get("v"), 2)  # noqa: SLF001

        # A deferred (not dropped) event was published.
        self.assertEqual(len(published), 1)
        topic, payload = published[0]
        self.assertEqual(topic, "hdf.flush_batch_deferred")
        self.assertEqual(payload.get("queue_max"), 1)
        self.assertEqual(payload.get("deferred_total"), 1)
        self.assertIn("queue_depth", payload)

    def test_overflow_event_is_rate_limited_to_one_per_second(self) -> None:
        writer = self._make_writer()
        self._shrink_bg_queue(writer)
        published: list[tuple[str, dict]] = []

        def fake_publish(*, topic, payload, **_kw) -> bool:
            published.append((topic, dict(payload)))
            return True

        writer._publish_process_event = fake_publish  # type: ignore[method-assign]  # noqa: SLF001

        # First put fills the queue.
        self._seed_buf_with_row(writer, {"device_id": "dev1", "v": 1})
        self.assertTrue(writer._enqueue_flush_batch(force_flush=True))  # noqa: SLF001

        # First overflow publishes a deferred event.
        self._seed_buf_with_row(writer, {"device_id": "dev1", "v": 2})
        self.assertFalse(writer._enqueue_flush_batch(force_flush=True))  # noqa: SLF001
        self.assertEqual(len(published), 1)

        # Second overflow within the 1-second window: counter still bumps,
        # but no additional event publish (rate-limited).
        self.assertFalse(writer._enqueue_flush_batch(force_flush=True))  # noqa: SLF001
        self.assertEqual(writer._deferred_flush_batches, 2)  # noqa: SLF001
        self.assertEqual(
            writer._error_counts.get("bg.flush_batch.deferred"),
            2,  # noqa: SLF001
        )
        self.assertEqual(len(published), 1)

        # Advance the rate-limit window and a new overflow publishes again.
        writer._last_flush_defer_event_mono = time.monotonic() - 2.0  # noqa: SLF001
        self.assertFalse(writer._enqueue_flush_batch(force_flush=True))  # noqa: SLF001
        self.assertEqual(len(published), 2)
        self.assertEqual(published[-1][1].get("deferred_total"), 3)


class HdfWriterFlushBatchDeferTests(unittest.TestCase):
    """Coverage for the defer-when-full path on `_enqueue_flush_batch`.

    With `force_flush=False`, an overflowing bg queue causes the writer
    to leave `_buf`/`_event_buf` rows in place (the 200k in-memory deque
    already handles bounded overflow) and only snapshot-and-discard the
    unbounded `_stream_buffers` and `_pending_stream_metadata` dicts.
    A `hdf.flush_batch_deferred` event is published, rate-limited to
    once per second. Force-flush callers still hit the legacy drop path.
    """

    def _make_writer(self) -> HdfWriter:
        return HdfWriter(
            out_dir="data",
            filename=None,
            manager_rpc="tcp://127.0.0.1:65553",
            manager_pub="tcp://127.0.0.1:65554",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def _shrink_bg_queue(self, writer: HdfWriter) -> None:
        writer._bg_queue = queue.Queue(maxsize=1)  # type: ignore[assignment]  # noqa: SLF001

    def _fill_bg_queue(self, writer: HdfWriter) -> None:
        writer._bg_queue.put_nowait(_FlushBatch())  # noqa: SLF001

    def test_overflow_defers_when_force_flush_false(self) -> None:
        writer = self._make_writer()
        self._shrink_bg_queue(writer)
        published: list[tuple[str, dict]] = []

        def fake_publish(*, topic, payload, **_kw) -> bool:
            published.append((topic, dict(payload)))
            return True

        writer._publish_process_event = fake_publish  # type: ignore[method-assign]  # noqa: SLF001

        # Saturate the bg queue and populate the in-memory deque with N rows.
        self._fill_bg_queue(writer)
        n_rows = 5
        seed_rows = [{"device_id": "dev1", "v": i} for i in range(n_rows)]
        writer._buf = deque(seed_rows)  # noqa: SLF001

        result = writer._enqueue_flush_batch(force_flush=False)  # noqa: SLF001

        # Deferred: returns False but does NOT drop the snapshot.
        self.assertFalse(result)
        self.assertEqual(writer._deferred_flush_batches, 1)  # noqa: SLF001
        self.assertEqual(writer._dropped_flush_batches, 0)  # noqa: SLF001
        self.assertEqual(
            writer._error_counts.get("bg.flush_batch.deferred"),
            1,  # noqa: SLF001
        )
        self.assertIsNone(  # noqa: SLF001 — `_error_counts` only carries the deferred bucket
            writer._error_counts.get("bg.flush_batch.dropped")
        )

        # Rows are preserved in the in-memory deque.
        self.assertEqual(len(writer._buf or []), n_rows)  # noqa: SLF001
        self.assertEqual(list(writer._buf or []), seed_rows)  # noqa: SLF001

        # Defer event published with the expected payload shape.
        self.assertEqual(len(published), 1)
        topic, payload = published[0]
        self.assertEqual(topic, "hdf.flush_batch_deferred")
        self.assertEqual(payload.get("queue_max"), 1)
        self.assertEqual(payload.get("deferred_total"), 1)
        self.assertEqual(payload.get("buffered_rows"), n_rows)
        self.assertIn("buffered_events", payload)
        self.assertIn("buffered_streams", payload)

    def test_defer_preserves_stream_buffers(self) -> None:
        writer = self._make_writer()
        self._shrink_bg_queue(writer)
        writer._publish_process_event = (  # type: ignore[method-assign]  # noqa: SLF001
            lambda **_kw: True
        )

        self._fill_bg_queue(writer)
        seed_rows = [{"device_id": "dev1", "v": 1}]
        writer._buf = deque(seed_rows)  # noqa: SLF001
        # Stream-buffer shape: {(device_id, stream): {col: list[value]}}.
        stream_buffers = {
            ("dev1", "streamA"): {"data": [b"x", b"y", b"z"]},
            ("dev1", "streamB"): {"data": [b"w"]},
        }
        writer._stream_buffers = {  # noqa: SLF001
            k: dict(v) for k, v in stream_buffers.items()
        }
        writer._pending_stream_metadata = {  # noqa: SLF001
            ("dev1", "streamA"): {"units": "V"},
        }

        result = writer._enqueue_flush_batch(force_flush=False)  # noqa: SLF001

        self.assertFalse(result)
        # Non-dropping: the reservoir is fully preserved so nothing is lost.
        self.assertEqual(writer._stream_buffers, stream_buffers)  # noqa: SLF001
        self.assertEqual(
            writer._pending_stream_metadata,  # noqa: SLF001
            {("dev1", "streamA"): {"units": "V"}},
        )
        self.assertEqual(list(writer._buf or []), seed_rows)  # noqa: SLF001

    def test_defer_event_rate_limited(self) -> None:
        writer = self._make_writer()
        self._shrink_bg_queue(writer)
        published: list[tuple[str, dict]] = []

        def fake_publish(*, topic, payload, **_kw) -> bool:
            published.append((topic, dict(payload)))
            return True

        writer._publish_process_event = fake_publish  # type: ignore[method-assign]  # noqa: SLF001

        self._fill_bg_queue(writer)
        writer._buf = deque([{"device_id": "dev1", "v": 1}])  # noqa: SLF001

        # First defer publishes an event.
        self.assertFalse(writer._enqueue_flush_batch(force_flush=False))  # noqa: SLF001
        self.assertEqual(len(published), 1)

        # Second defer within the 1-second window: counter still bumps,
        # but no additional event publish.
        self.assertFalse(writer._enqueue_flush_batch(force_flush=False))  # noqa: SLF001
        self.assertEqual(writer._deferred_flush_batches, 2)  # noqa: SLF001
        self.assertEqual(len(published), 1)

        # Advance the rate-limit window and a new defer publishes again.
        writer._last_flush_defer_event_mono = time.monotonic() - 2.0  # noqa: SLF001
        self.assertFalse(writer._enqueue_flush_batch(force_flush=False))  # noqa: SLF001
        self.assertEqual(len(published), 2)
        self.assertEqual(published[-1][1].get("deferred_total"), 3)


class HdfWriterLosslessHandoffTests(unittest.TestCase):
    """Pins the non-dropping hand-off + drain guarantees introduced to stop the
    writer losing frames/telemetry between the main loop and the bg thread."""

    @staticmethod
    def _make_writer(out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65541",
            manager_pub="tcp://127.0.0.1:65542",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    @staticmethod
    def _u16_payload(value: int) -> bytes:
        return np.asarray([value], dtype=np.uint16).tobytes()

    @staticmethod
    def _fake_reader() -> object:
        class _Layout:
            dtype = np.dtype("uint16")
            shape = (1,)

        class _Reader:
            layout = _Layout()

        return _Reader()

    def _configure(self, writer: HdfWriter, h5: "h5py.File") -> None:
        meta = writer._build_measurement_metadata(  # noqa: SLF001
            profile_id=None, values=None, require_profile=False
        )
        writer._configure_active_file(  # noqa: SLF001
            h5, write_every_s=1.0, load_manager_state=False, measurement_meta=meta
        )

    def _seed_stream(self, writer: HdfWriter, key, seqs) -> None:
        for s in seqs:
            writer._store_context_for_seq(  # noqa: SLF001
                key=key, seq=s, context_id=100 + s, now_mono=1.0
            )
        writer._append_chunk_ready_events(  # noqa: SLF001
            key=key,
            reader=self._fake_reader(),
            events=[
                {
                    "seq": s,
                    "payload": self._u16_payload(s),
                    "t0_mono_ns": s,
                    "t0_wall_ns": s,
                }
                for s in seqs
            ],
            initial_last_seq=seqs[0] - 1,
            now_mono=1.0,
        )

    def test_record_context_defers_and_bg_writes_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "ctx.h5", "w") as h5:
                self._configure(writer, h5)
                # Deferred: buffered on the main thread, NOT written to h5py.
                writer._record_context(7, {"amp": 1.0})  # noqa: SLF001
                writer._record_context(7, {"amp": 1.0})  # dedup  # noqa: SLF001
                self.assertEqual(len(writer._pending_context_rows), 1)  # noqa: SLF001
                self.assertEqual(writer._context_table_ds.shape[0], 0)  # noqa: SLF001
                # Bg write path drains + persists it.
                _r, _e, _s, _m, context_rows = writer._snapshot_main_loop_buffers()  # noqa: SLF001
                self.assertEqual(len(context_rows), 1)
                self.assertEqual(writer._pending_context_rows, [])  # noqa: SLF001
                writer._handle_flush_batch(  # noqa: SLF001
                    _FlushBatch(context_rows=context_rows, force_flush=True)
                )
                self.assertEqual(writer._context_table_ds.shape[0], 1)  # noqa: SLF001
                self.assertEqual(
                    int(writer._context_table_ds[0]["context_id"]),
                    7,  # noqa: SLF001
                )

    def test_stream_handoff_via_snapshot_is_lossless(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            with h5py.File(root / "lossless.h5", "w") as h5:
                self._configure(writer, h5)
                key = ("trace1", "trace")
                seqs = list(range(1, 51))
                self._seed_stream(writer, key, seqs)
                # Simulate the bg hand-off: self-contained snapshot -> bg write.
                rows, event_rows, stream_buffers, stream_meta, context_rows = (
                    writer._snapshot_main_loop_buffers()  # noqa: SLF001
                )
                # stream_meta carries dtype/shape/session so the bg write needs
                # none of the main-owned maps.
                self.assertIn(key, stream_meta)
                writer._handle_flush_batch(  # noqa: SLF001
                    _FlushBatch(
                        buffered_rows=rows,
                        event_rows=event_rows,
                        stream_batches=stream_buffers,
                        stream_meta=stream_meta,
                        context_rows=context_rows,
                        force_flush=True,
                    )
                )
                dsets = writer._stream_datasets[("trace1", "trace", 1)]  # noqa: SLF001
                self.assertEqual(list(dsets["seq"][...]), seqs)
                self.assertEqual(int(dsets["data"].attrs["dropped_total"]), 0)

    def test_deferred_stream_batch_lands_after_queue_drains(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            writer._bg_queue = queue.Queue(maxsize=1)  # noqa: SLF001
            writer._publish_process_event = lambda **_k: True  # type: ignore[method-assign]  # noqa: SLF001,E731
            with h5py.File(root / "defer.h5", "w") as h5:
                self._configure(writer, h5)
                _drop_run_in_progress_checks(writer)
                key = ("trace1", "trace")
                seqs = list(range(1, 6))
                self._seed_stream(writer, key, seqs)
                # Saturate the queue so the enqueue defers (non-dropping).
                writer._bg_queue.put_nowait(_FlushBatch())  # noqa: SLF001
                self.assertFalse(
                    writer._enqueue_flush_batch(force_flush=True)  # noqa: SLF001
                )
                # Reservoir preserved — nothing dropped.
                self.assertEqual(len(writer._stream_buffers[key]["data"]), 5)  # noqa: SLF001
                # Drain the placeholder, enqueue again (now succeeds), process it.
                writer._bg_queue.get_nowait()  # noqa: SLF001
                self.assertTrue(
                    writer._enqueue_flush_batch(force_flush=True)  # noqa: SLF001
                )
                writer._handle_flush_batch(writer._bg_queue.get_nowait())  # noqa: SLF001
                dsets = writer._stream_datasets[("trace1", "trace", 1)]  # noqa: SLF001
                self.assertEqual(list(dsets["seq"][...]), seqs)

    def test_stop_writing_flushes_buffered_streams_before_close(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            new_file = writer._start_writing_file(filename="stopflush.h5")  # noqa: SLF001
            key = ("trace1", "trace")
            seqs = [1, 2, 3]
            self._seed_stream(writer, key, seqs)
            # No bg thread running, so quiesce is a no-op and the synchronous
            # drain writes the live reservoir before the file closes.
            old = writer._stop_writing_file()  # noqa: SLF001
            self.assertEqual(old, new_file)
            with h5py.File(new_file, "r") as h5:
                ds = h5["streams/trace1/trace/session_001/seq"]
                self.assertEqual(list(ds[...]), seqs)

    def test_close_drains_leftover_queued_batch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            writer = self._make_writer(str(root))
            new_file = writer._start_writing_file(filename="closeflush.h5")  # noqa: SLF001
            key = ("trace1", "trace")
            seqs = [1, 2, 3, 4]
            self._seed_stream(writer, key, seqs)
            # Snapshot into a batch and put it on the queue WITHOUT a bg thread
            # to consume it (simulates a batch left queued when the bg thread
            # stopped). close() must drain it before closing the file.
            rows, event_rows, stream_buffers, stream_meta, context_rows = (
                writer._snapshot_main_loop_buffers()  # noqa: SLF001
            )
            writer._bg_queue.put_nowait(  # noqa: SLF001
                _FlushBatch(
                    buffered_rows=rows,
                    event_rows=event_rows,
                    stream_batches=stream_buffers,
                    stream_meta=stream_meta,
                    context_rows=context_rows,
                    force_flush=True,
                )
            )
            writer.close()
            with h5py.File(new_file, "r") as h5:
                ds = h5["streams/trace1/trace/session_001/seq"]
                self.assertEqual(list(ds[...]), seqs)


class WritingActiveTelemetryTests(unittest.TestCase):
    def test_process_telemetry_schema_declares_writing_active(self) -> None:
        proc = object.__new__(HdfWriter)
        schema = proc.process_telemetry_schema()
        self.assertEqual(
            schema, [{"name": "writing_active", "dtype": "bool", "units": ""}]
        )

    def test_publish_writing_active_sends_schema_then_signal(self) -> None:
        import experiment_control.processes.hdf_writer as hw

        calls: list[dict] = []

        def _fake_rpc(_ctx, _endpoint, payload, timeout_ms=2000):
            calls.append(payload)
            return {"ok": True}

        proc = object.__new__(HdfWriter)
        proc._process_id = "hdf_writer"
        proc._ctx = None
        proc._manager_rpc = "tcp://127.0.0.1:1"
        proc._rpc_timeout_ms = 2000
        proc._writing_active_rpc_timeout_ms = 1000
        proc._writing_active = True
        proc._writing_active_schema_advertised = False

        orig = hw._manager_rpc
        hw._manager_rpc = _fake_rpc
        try:
            proc._publish_writing_active_telemetry()
            # second call: schema already advertised, only the signal goes out
            proc._publish_writing_active_telemetry()
        finally:
            hw._manager_rpc = orig

        # First pass: schema advertise + telemetry publish; second pass: publish only.
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0]["type"], "manager.process_telemetry.schema.advertise")
        self.assertEqual(calls[1]["type"], "manager.events.publish")
        self.assertEqual(calls[1]["topic"], "manager.process_telemetry_update")
        sig = calls[1]["payload"]["signals"]["writing_active"]
        self.assertEqual(sig["value"], True)
        self.assertEqual(sig["quality"], "OK")
        self.assertEqual(calls[2]["type"], "manager.events.publish")

    def test_schedule_skips_when_previous_publish_in_flight(self) -> None:
        submitted: list = []

        class _Fut:
            def __init__(self, done: bool) -> None:
                self._done = done

            def done(self) -> bool:
                return self._done

        class _Exec:
            def submit(self, fn, *a, **k):
                submitted.append(fn)
                return _Fut(False)

        proc = object.__new__(HdfWriter)
        proc._process_id = "hdf_writer"
        proc._telemetry_executor = _Exec()
        proc._telemetry_future = None

        # First schedule submits.
        proc._schedule_writing_active_publish()
        self.assertEqual(len(submitted), 1)
        # Second schedule while the future is not done -> skip (no pile-up).
        proc._schedule_writing_active_publish()
        self.assertEqual(len(submitted), 1)
        # Once the prior future is done, a new schedule submits again.
        proc._telemetry_future = _Fut(True)
        proc._schedule_writing_active_publish()
        self.assertEqual(len(submitted), 2)

    def test_schedule_noop_without_process_id(self) -> None:
        submitted: list = []

        class _Exec:
            def submit(self, fn, *a, **k):
                submitted.append(fn)
                return None

        proc = object.__new__(HdfWriter)
        proc._process_id = ""
        proc._telemetry_executor = _Exec()
        proc._telemetry_future = None
        proc._schedule_writing_active_publish()
        self.assertEqual(submitted, [])


class HdfWriterRunMetadataCaptureTests(unittest.TestCase):
    """Required file-open snapshots use declared targets and per-device timeouts."""

    def test_capture_run_metadata_runs_rpcs_in_parallel(self) -> None:
        writer = _make_bg_test_writer()
        writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[assignment]  # noqa: SLF001
            f"d{i}": {
                "device_id": f"d{i}",
                "registered": True,
                "rpc_endpoint": f"inproc://d{i}",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "RUNNING"},
                "effective_rpc_timeout_ms": 1000 + i,
                "source_kind": "local",
                "is_remote": False,
            }
            for i in range(10)
        }
        lock = threading.Lock()
        active = [0]
        peak = [0]

        import experiment_control.processes.hdf_writer as hw

        def collect(*, device_id: str, action: str, timeout_ms: int) -> object:
            _ = action, timeout_ms
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.3)
            with lock:
                active[0] -= 1
            return hw._OptionalDeviceActionResult(  # noqa: SLF001
                ok=True,
                result={"device": device_id},
            )

        writer._call_optional_device_action_result = collect  # type: ignore[assignment]  # noqa: SLF001
        configs = [
            {"device_id": f"d{i}", "run_meta_calls": [{"method": "snapshot"}]}
            for i in range(10)
        ]
        t0 = time.monotonic()
        results = writer._collect_required_run_metadata(configs)  # noqa: SLF001
        elapsed = time.monotonic() - t0
        self.assertEqual(peak[0], 10, "not all collect RPCs ran concurrently")
        self.assertLess(elapsed, 10 * 0.3 * 0.8, "capture ran serially")
        self.assertEqual(
            {device_id for device_id, _ in results},
            {f"d{i}" for i in range(10)},
        )

    def test_capture_run_metadata_rejects_unavailable_status_targets(self) -> None:
        writer = _make_bg_test_writer()
        writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[assignment]  # noqa: SLF001
            "online": {
                "device_id": "online",
                "registered": True,
                "rpc_endpoint": "inproc://online",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "RUNNING"},
                "effective_rpc_timeout_ms": 1000,
                "source_kind": "local",
                "is_remote": False,
            },
            "unregistered": {
                "device_id": "unregistered",
                "registered": False,
                "rpc_endpoint": None,
                "liveness": "OFFLINE",
                "driver_process": {"state": "STOPPED"},
                "effective_rpc_timeout_ms": 1000,
                "source_kind": "local",
                "is_remote": False,
            },
            "stopped": {
                "device_id": "stopped",
                "registered": True,
                "rpc_endpoint": "inproc://stopped",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "EXITED"},
                "effective_rpc_timeout_ms": 1000,
                "source_kind": "local",
                "is_remote": False,
            },
            "offline": {
                "device_id": "offline",
                "registered": True,
                "rpc_endpoint": "inproc://offline",
                "liveness": "OFFLINE",
                "device_reachable": False,
                "driver_process": {"state": "RUNNING"},
                "effective_rpc_timeout_ms": 1000,
                "source_kind": "local",
                "is_remote": False,
            },
            "remote": {
                "device_id": "remote",
                "registered": True,
                "rpc_endpoint": "tcp://peer:6000",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "FEDERATED"},
                "effective_rpc_timeout_ms": 5000,
                "source_kind": "federated",
                "is_remote": True,
            },
        }
        calls: list[str] = []
        published: list[dict] = []
        writer._publish_process_event = (  # type: ignore[method-assign]  # noqa: SLF001
            lambda **kw: published.append(kw) or True
        )

        import experiment_control.processes.hdf_writer as hw

        def collect(*, device_id: str, action: str, timeout_ms: int) -> object:
            _ = action, timeout_ms
            calls.append(device_id)
            return hw._OptionalDeviceActionResult(  # noqa: SLF001
                ok=True,
                result={"device": device_id},
            )

        writer._call_optional_device_action_result = collect  # type: ignore[assignment]  # noqa: SLF001
        configs = [
            {"device_id": device_id, "run_meta_calls": [{"method": "snapshot"}]}
            for device_id in ("online", "unregistered", "stopped", "offline", "remote")
        ]

        with self.assertRaisesRegex(RuntimeError, "required run metadata unavailable"):
            writer._collect_required_run_metadata(configs)  # noqa: SLF001

        self.assertEqual(calls, [])
        reasons = {
            item["payload"]["device_id"]: item["payload"]["reason"]
            for item in published
            if item.get("topic") == "hdf.metadata_unavailable"
        }
        self.assertEqual(reasons["unregistered"], "no_rpc_endpoint")
        self.assertEqual(reasons["stopped"], "driver_not_running")
        self.assertEqual(reasons["offline"], "device_not_reachable")
        self.assertNotIn("remote", reasons)

    def test_capture_run_metadata_rpc_failure_is_fatal(self) -> None:
        import experiment_control.processes.hdf_writer as hw

        writer = _make_bg_test_writer()
        writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[assignment]  # noqa: SLF001
            "good": {
                "device_id": "good",
                "registered": True,
                "rpc_endpoint": "inproc://good",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "RUNNING"},
                "effective_rpc_timeout_ms": 1000,
                "source_kind": "local",
                "is_remote": False,
            },
            "bad": {
                "device_id": "bad",
                "registered": True,
                "rpc_endpoint": "inproc://bad",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "RUNNING"},
                "effective_rpc_timeout_ms": 3000,
                "source_kind": "local",
                "is_remote": False,
            },
        }
        published: list[dict] = []
        publish_threads: list[str] = []

        def publish(**kw: object) -> bool:
            publish_threads.append(threading.current_thread().name)
            published.append(kw)  # type: ignore[arg-type]
            return True

        writer._publish_process_event = publish  # type: ignore[method-assign]  # noqa: SLF001
        orig = hw._manager_rpc
        try:
            hw._manager_rpc = (  # type: ignore[assignment]
                lambda ctx, ep, payload, timeout_ms=2000: (
                    {"status": "OK", "result": {"device": payload["device_id"]}}
                    if payload["device_id"] == "good"
                    else {
                        "ok": False,
                        "error": {
                            "code": "driver_not_running",
                            "message": "driver not running",
                        },
                    }
                )
            )
            with self.assertRaisesRegex(RuntimeError, "bad: driver_not_running"):
                writer._collect_required_run_metadata(  # noqa: SLF001
                    [
                        {
                            "device_id": device_id,
                            "run_meta_calls": [{"method": "snapshot"}],
                        }
                        for device_id in ("good", "bad")
                    ]
                )
        finally:
            hw._manager_rpc = orig  # type: ignore[assignment]

        failures = [
            item["payload"]
            for item in published
            if item.get("topic") == "hdf.metadata_unavailable"
        ]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["device_id"], "bad")
        self.assertEqual(failures[0]["reason"], "driver_not_running")
        self.assertFalse(
            any(name.startswith("hdf-runmeta") for name in publish_threads)
        )

    def test_capture_run_metadata_rejects_invalid_result(self) -> None:
        import experiment_control.processes.hdf_writer as hw

        writer = _make_bg_test_writer()
        writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[assignment]  # noqa: SLF001
            "d0": {
                "device_id": "d0",
                "registered": True,
                "rpc_endpoint": "inproc://d0",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "RUNNING"},
                "effective_rpc_timeout_ms": 1000,
                "source_kind": "local",
                "is_remote": False,
            }
        }
        writer._call_optional_device_action_result = (  # type: ignore[assignment]  # noqa: SLF001
            lambda **kw: hw._OptionalDeviceActionResult(  # noqa: SLF001
                ok=True,
                result=[kw["device_id"]],
            )
        )
        with self.assertRaisesRegex(RuntimeError, "d0: invalid_run_metadata"):
            writer._collect_required_run_metadata(  # noqa: SLF001
                [{"device_id": "d0", "run_meta_calls": [{"method": "snapshot"}]}]
            )

    def test_devices_without_run_meta_calls_are_not_targets(self) -> None:
        writer = _make_bg_test_writer()
        writer._fetch_run_metadata_status_map = (  # type: ignore[method-assign]  # noqa: SLF001
            lambda: self.fail("status should not be fetched")
        )
        self.assertEqual(
            writer._collect_required_run_metadata([{"device_id": "d0"}]),  # noqa: SLF001
            [],
        )

    def test_invalid_run_meta_calls_configuration_is_fatal(self) -> None:
        writer = _make_bg_test_writer()
        with self.assertRaisesRegex(RuntimeError, "invalid run_meta_calls.*d0"):
            writer._collect_required_run_metadata(  # noqa: SLF001
                [{"device_id": "d0", "run_meta_calls": "not-a-list"}]
            )

    def test_missing_effective_timeout_is_fatal(self) -> None:
        writer = _make_bg_test_writer()
        writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[method-assign]  # noqa: SLF001
            "d0": {
                "device_id": "d0",
                "registered": True,
                "rpc_endpoint": "inproc://d0",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "RUNNING"},
                "source_kind": "local",
                "is_remote": False,
            }
        }
        with self.assertRaisesRegex(RuntimeError, "invalid_effective_rpc_timeout"):
            writer._collect_required_run_metadata(  # noqa: SLF001
                [{"device_id": "d0", "run_meta_calls": [{"method": "snapshot"}]}]
            )

    def test_optional_device_action_accepts_status_ok_envelope(self) -> None:
        """Device commands routed via the manager return the raw driver
        envelope {"status": "OK", "result"} on success; only manager-level
        failures use {"ok": False}. _call_optional_device_action must accept
        both, else every collect_run_metadata is dropped (empty /run_metadata)."""
        import experiment_control.processes.hdf_writer as hw

        writer = _make_bg_test_writer()
        orig = hw._manager_rpc
        try:
            hw._manager_rpc = (  # type: ignore[assignment]
                lambda ctx, ep, payload, timeout_ms=2000: {
                    "id": 1,
                    "status": "OK",
                    "result": {"sample_rate_hz": 1.0},
                }
            )
            got = writer._call_optional_device_action(  # noqa: SLF001
                device_id="d0", action="collect_run_metadata", timeout_ms=500
            )
            self.assertEqual(got, {"sample_rate_hz": 1.0})

            hw._manager_rpc = (  # type: ignore[assignment]
                lambda *a, **k: {"ok": False, "error": {"code": "driver_not_running"}}
            )
            self.assertIsNone(
                writer._call_optional_device_action(  # noqa: SLF001
                    device_id="d0", action="collect_run_metadata", timeout_ms=500
                )
            )

            hw._manager_rpc = (  # type: ignore[assignment]
                lambda *a, **k: {"id": 1, "status": "ERROR", "error": "disconnected"}
            )
            self.assertIsNone(
                writer._call_optional_device_action(  # noqa: SLF001
                    device_id="d0", action="collect_run_metadata", timeout_ms=500
                )
            )
        finally:
            hw._manager_rpc = orig  # type: ignore[assignment]

    def test_file_is_not_active_until_required_metadata_succeeds(self) -> None:
        writer = _make_bg_test_writer()
        writer._fetch_schema_with_backoff = lambda **k: None  # type: ignore[assignment]  # noqa: SLF001
        writer._fetch_process_schema_best_effort = lambda: None  # type: ignore[assignment]  # noqa: SLF001
        writer._fetch_config_with_backoff = (  # type: ignore[assignment]  # noqa: SLF001
            lambda **k: [
                {"device_id": device_id, "run_meta_calls": [{"method": "snapshot"}]}
                for device_id in ("d0", "d1")
            ]
        )
        writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[assignment]  # noqa: SLF001
            device_id: {
                "device_id": device_id,
                "registered": True,
                "rpc_endpoint": f"inproc://{device_id}",
                "liveness": "ONLINE",
                "device_reachable": True,
                "driver_process": {"state": "RUNNING"},
                "effective_rpc_timeout_ms": 1000,
                "source_kind": "local",
                "is_remote": False,
            }
            for device_id in ("d0", "d1")
        }

        import experiment_control.processes.hdf_writer as hw

        active_during_call: list[bool] = []

        def slow_collect(*, device_id: str, action: str, timeout_ms: int) -> object:
            _ = action, timeout_ms
            active_during_call.append(writer._h5 is not None)  # noqa: SLF001
            time.sleep(0.2)
            return hw._OptionalDeviceActionResult(  # noqa: SLF001
                ok=True,
                result={"device": device_id, "sample_rate_hz": 1.0},
            )

        writer._call_optional_device_action_result = slow_collect  # type: ignore[assignment]  # noqa: SLF001
        with _temp_dir() as td:
            with h5py.File(Path(td) / "required.h5", "w") as h5:
                meta = writer._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                t0 = time.monotonic()
                with writer._h5_lock:  # noqa: SLF001
                    writer._configure_active_file(  # noqa: SLF001
                        h5,
                        write_every_s=1.0,
                        load_manager_state=True,
                        measurement_meta=meta,
                    )
                elapsed = time.monotonic() - t0
                self.assertGreaterEqual(elapsed, 0.18)
                self.assertEqual(active_during_call, [False, False])
                self.assertEqual(set(h5["run_metadata"].keys()), {"d0", "d1"})

    def test_start_failure_removes_partial_file_and_stays_inactive(self) -> None:
        import experiment_control.processes.hdf_writer as hw

        with _temp_dir() as td:
            writer = _make_bg_test_writer()
            writer._out_dir = Path(td)  # noqa: SLF001
            writer._process_id = "hdf_writer"  # noqa: SLF001
            writer._fetch_config_with_backoff = lambda **k: [  # type: ignore[method-assign]  # noqa: SLF001
                {"device_id": "d0", "run_meta_calls": [{"method": "snapshot"}]}
            ]
            writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[method-assign]  # noqa: SLF001
                "d0": {
                    "device_id": "d0",
                    "registered": True,
                    "rpc_endpoint": "inproc://d0",
                    "liveness": "ONLINE",
                    "device_reachable": True,
                    "driver_process": {"state": "RUNNING"},
                    "effective_rpc_timeout_ms": 1000,
                    "source_kind": "local",
                    "is_remote": False,
                }
            }
            writer._call_optional_device_action_result = (  # type: ignore[method-assign]  # noqa: SLF001
                lambda **k: hw._OptionalDeviceActionResult(  # noqa: SLF001
                    ok=False, reason="driver_not_running"
                )
            )

            with self.assertRaisesRegex(RuntimeError, "d0: driver_not_running"):
                writer._start_writing_file(filename="failed.h5")  # noqa: SLF001

            self.assertIsNone(writer._h5)  # noqa: SLF001
            self.assertFalse((Path(td) / "failed.h5").exists())

    def test_rotate_failure_keeps_old_file_active(self) -> None:
        import experiment_control.processes.hdf_writer as hw

        with _temp_dir() as td:
            writer = _make_bg_test_writer()
            writer._out_dir = Path(td)  # noqa: SLF001
            writer._start_writing_file(filename="old.h5")  # noqa: SLF001
            old_h5 = writer._h5  # noqa: SLF001
            writer._process_id = "hdf_writer"  # noqa: SLF001
            writer._fetch_config_with_backoff = lambda **k: [  # type: ignore[method-assign]  # noqa: SLF001
                {"device_id": "d0", "run_meta_calls": [{"method": "snapshot"}]}
            ]
            writer._fetch_run_metadata_status_map = lambda: {  # type: ignore[method-assign]  # noqa: SLF001
                "d0": {
                    "device_id": "d0",
                    "registered": True,
                    "rpc_endpoint": "inproc://d0",
                    "liveness": "ONLINE",
                    "device_reachable": True,
                    "driver_process": {"state": "RUNNING"},
                    "effective_rpc_timeout_ms": 1000,
                    "source_kind": "local",
                    "is_remote": False,
                }
            }
            writer._call_optional_device_action_result = (  # type: ignore[method-assign]  # noqa: SLF001
                lambda **k: hw._OptionalDeviceActionResult(  # noqa: SLF001
                    ok=False, reason="rpc_failed"
                )
            )

            with self.assertRaisesRegex(RuntimeError, "d0: rpc_failed"):
                writer._rotate_file(filename="new.h5")  # noqa: SLF001

            self.assertIs(writer._h5, old_h5)  # noqa: SLF001
            self.assertTrue(bool(old_h5))
            self.assertFalse((Path(td) / "new.h5").exists())
            writer._stop_writing_file()  # noqa: SLF001


class HdfWriterProcessDisableTests(unittest.TestCase):
    """Disabling process telemetry from the HDF file, a separate namespace
    from device disable (federated processes in particular)."""

    @staticmethod
    def _make_writer(out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65561",
            manager_pub="tcp://127.0.0.1:65562",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_device_and_process_filters_are_separate_namespaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = self._make_writer(td)
            w._disabled_devices = {"shared_id"}  # noqa: SLF001
            w._disabled_processes = {"proc1"}  # noqa: SLF001
            # Device filter ignores the process disable and vice versa.
            self.assertFalse(w._is_device_enabled("shared_id"))  # noqa: SLF001
            self.assertTrue(w._is_device_enabled("proc1"))  # noqa: SLF001
            self.assertFalse(w._is_process_enabled("proc1"))  # noqa: SLF001
            self.assertTrue(w._is_process_enabled("shared_id"))  # noqa: SLF001

    def test_ingest_process_schema_skips_disabled_and_reports_seen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "p.h5", "w") as h5:
                grp = h5.require_group("process_telemetry")
                datasets: dict = {}
                device_map: dict = {}
                schema = {
                    "processes": [
                        {
                            "process_id": "p1",
                            "signals": ["x"],
                            "dtypes": ["float64"],
                            "units": [""],
                        },
                        {
                            "process_id": "p2",
                            "signals": ["y"],
                            "dtypes": ["float64"],
                            "units": [""],
                        },
                    ]
                }
                seen = _ingest_process_schema(
                    schema,
                    grp,
                    datasets,
                    device_map,
                    write_enabled=lambda pid: pid != "p2",
                )
                self.assertEqual(seen, {"p1", "p2"})
                self.assertIn("p1", datasets)  # enabled -> dataset created
                self.assertNotIn("p2", datasets)  # disabled -> no dataset
                self.assertEqual(datasets["p1"].attrs["source_kind"], "process")

    def test_process_telemetry_gated_by_process_filter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = self._make_writer(td)
            w._buf = deque(maxlen=1000)  # noqa: SLF001
            handlers = w._build_topic_handlers()  # noqa: SLF001
            handler = handlers["manager.process_telemetry_update"]
            msg = {
                "process_id": "spb_microwave",
                "version": 1,
                "signals": {"lock": {"value": 1.0}},
                "ts": {"t_wall": 1.0, "t_mono": 1.0},
            }
            # Disabled: registered as known, but not buffered.
            w._disabled_processes = {"spb_microwave"}  # noqa: SLF001
            handler(msg)
            self.assertIn("spb_microwave", w._known_process_ids)  # noqa: SLF001
            self.assertEqual(len(w._buf), 0)  # noqa: SLF001
            # Enabled: buffered.
            w._disabled_processes = set()  # noqa: SLF001
            handler(msg)
            self.assertEqual(len(w._buf), 1)  # noqa: SLF001
            self.assertEqual(list(w._buf)[0]["device_id"], "spb_microwave")  # noqa: SLF001

    def test_process_telemetry_rows_persist_seq_and_t_wall_recv(self) -> None:
        # The process path reuses the device row writer, so the producer's
        # seq and the manager's ts.t_wall_recv must land in the
        # /process_telemetry/<id> row (they were -1 / NaN when neither was
        # carried on the process telemetry payload).
        with tempfile.TemporaryDirectory() as td:
            w = self._make_writer(td)
            w._buf = deque(maxlen=1000)  # noqa: SLF001
            with h5py.File(Path(td) / "proc_rows.h5", "w") as h5:
                meta = w._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                with w._h5_lock:  # noqa: SLF001
                    w._configure_active_file(  # noqa: SLF001
                        h5,
                        write_every_s=1.0,
                        load_manager_state=False,
                        measurement_meta=meta,
                    )
                    assert w._process_telemetry_group is not None  # noqa: SLF001
                    _ingest_process_schema(
                        {
                            "processes": [
                                {
                                    "process_id": "spb_microwave",
                                    "signals": ["lock"],
                                    "dtypes": ["float64"],
                                    "units": [""],
                                }
                            ]
                        },
                        w._process_telemetry_group,  # noqa: SLF001
                        w._datasets,  # noqa: SLF001
                        w._device_map,  # noqa: SLF001
                        write_enabled=lambda _pid: True,
                    )
                    handler = w._build_topic_handlers()[  # noqa: SLF001
                        "manager.process_telemetry_update"
                    ]
                    handler(
                        {
                            "process_id": "spb_microwave",
                            "version": 1,
                            "seq": 7,
                            "signals": {"lock": {"value": 1.0}},
                            "ts": {"t_wall": 100.0, "t_mono": 5.0, "t_wall_recv": 100.5},
                        }
                    )
                    w._write_buffered_rows_batch(list(w._buf))  # noqa: SLF001
                ds = w._datasets["spb_microwave"]  # noqa: SLF001
                self.assertTrue(ds.name.startswith("/process_telemetry/"))
                self.assertEqual(int(ds.shape[0]), 1)
                self.assertEqual(int(ds[0]["seq"]), 7)
                self.assertAlmostEqual(float(ds[0]["t_wall_recv"]), 100.5)
                self.assertAlmostEqual(float(ds[0]["lock"]), 1.0)

    def test_processes_toggle_rpc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = self._make_writer(td)
            w._known_process_ids = {"spb_microwave"}  # noqa: SLF001
            resp = w._rpc_hdf_processes_disable(  # noqa: SLF001
                {"params": {"process_ids": ["spb_microwave"]}}
            )
            self.assertTrue(resp["ok"])
            self.assertIn("spb_microwave", w._disabled_processes)  # noqa: SLF001
            self.assertEqual(resp["result"]["disabled_processes"], ["spb_microwave"])
            self.assertEqual(resp["result"]["changed"], ["spb_microwave"])
            # Filter state also surfaces known/enabled.
            self.assertIn("spb_microwave", resp["result"]["known_processes"])
            self.assertNotIn("spb_microwave", resp["result"]["enabled_known_processes"])

            resp2 = w._rpc_hdf_processes_enable(  # noqa: SLF001
                {"params": {"process_ids": ["spb_microwave"]}}
            )
            self.assertTrue(resp2["ok"])
            self.assertNotIn("spb_microwave", w._disabled_processes)  # noqa: SLF001
            self.assertIn("spb_microwave", resp2["result"]["enabled_known_processes"])

    def test_processes_toggle_rpc_requires_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = self._make_writer(td)
            resp = w._rpc_hdf_processes_disable({"params": {"process_ids": []}})  # noqa: SLF001
            self.assertFalse(resp["ok"])
            self.assertEqual(resp["error"]["code"], "invalid_params")


class HdfWriterStreamStartSkipsOldRingTests(unittest.TestCase):
    """On a fresh reader attach the writer must skip frames already buffered in
    the producer-owned, persistent SHM ring from before the writer (re)started,
    instead of replaying them into the new file."""

    @staticmethod
    def _make_writer(out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65571",
            manager_pub="tcp://127.0.0.1:65572",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    class _FakeReader:
        name = "cntx_fake"

        class layout:  # noqa: N801
            dtype = np.dtype("uint16")
            shape = (1,)

        def close(self) -> None:
            pass

    def test_fresh_attach_seeds_last_seq_to_initial_minus_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            w = self._make_writer(td)
            key = ("dev", "trace")
            with patch(
                "experiment_control.processes.hdf_writer.ShmRingReader.attach",
                return_value=self._FakeReader(),
            ):
                reader = w._ensure_chunk_ready_reader(  # noqa: SLF001
                    key=key,
                    device_id="dev",
                    stream="trace",
                    shm_name="cntx_fake",
                    initial_seq=1001,
                )
            self.assertIsNotNone(reader)
            # Seeded to just before the triggering chunk -> pre-existing frames
            # (seq <= 1000) are skipped, the triggering frame (1001) is kept.
            self.assertEqual(w._stream_last_seq[key], 1000)  # noqa: SLF001

    def test_fresh_attach_without_seq_falls_back_to_unset_sentinel(self) -> None:
        # A no-seq attach seeds `None` ("unset"), not 0 -- 0 would be
        # indistinguishable from a genuine seq-0 baseline and silently
        # disable gap counting for the first batch of events after this
        # attach (see HdfWriterLossAccountingTests for the gap-counting
        # regression this guards).
        with tempfile.TemporaryDirectory() as td:
            w = self._make_writer(td)
            key = ("dev", "trace")
            with patch(
                "experiment_control.processes.hdf_writer.ShmRingReader.attach",
                return_value=self._FakeReader(),
            ):
                w._ensure_chunk_ready_reader(  # noqa: SLF001
                    key=key,
                    device_id="dev",
                    stream="trace",
                    shm_name="cntx_fake",
                    initial_seq=None,
                )
            self.assertIsNone(w._stream_last_seq[key])  # noqa: SLF001

    def test_start_skips_frames_already_in_ring(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            name = f"ec_hdf_skip_{uuid.uuid4().hex}"
            w = self._make_writer(str(root))
            ring = ShmRingWriter.create(
                name=name,
                dtype=np.dtype("uint16"),
                shape=(1,),
                slot_count=16,
                layout_version=1,  # frame stream (no header last-seq hint)
            )
            try:
                # Frames buffered BEFORE the writer (re)started.
                for i in range(1, 6):
                    ring.write(
                        np.asarray([i], dtype=np.uint16), t0_mono_ns=i, t0_wall_ns=i
                    )
                with h5py.File(root / "s.h5", "w") as h5:
                    meta = w._build_measurement_metadata(  # noqa: SLF001
                        profile_id=None, values=None, require_profile=False
                    )
                    w._configure_active_file(  # noqa: SLF001
                        h5,
                        write_every_s=1.0,
                        load_manager_state=False,
                        measurement_meta=meta,
                    )
                    # New acquisition: one fresh frame + its chunk_ready.
                    new_seq = ring.write(
                        np.asarray([6], dtype=np.uint16), t0_mono_ns=6, t0_wall_ns=6
                    )
                    self.assertEqual(new_seq, 6)
                    w._handle_chunk_ready(  # noqa: SLF001
                        {
                            "device_id": "trace1",
                            "stream": "trace",
                            "shm_name": name,
                            "seq": new_seq,
                        }
                    )
                    key = ("trace1", "trace")
                    # Only the new frame was picked up; old 1..5 were skipped.
                    self.assertEqual(w._stream_last_seq[key], 6)  # noqa: SLF001
                    pending = set(
                        w._stream_pending_by_seq.get(key, {}).keys()  # noqa: SLF001
                    )
                    buf = w._stream_buffers.get(key, {})  # noqa: SLF001
                    buffered = set(buf.get("seq", []) if isinstance(buf, dict) else [])
                    self.assertEqual(pending | buffered, {6})
            finally:
                ring.close()
                ring.unlink()


class HdfWriterErrorAttributionTests(unittest.TestCase):
    """HDF errors must name the offending device/process: one bad device must
    not break init or a flush batch for the others, and the failure surfaces."""

    @staticmethod
    def _make_writer(out_dir: str) -> HdfWriter:
        return HdfWriter(
            out_dir=out_dir,
            filename=None,
            manager_rpc="tcp://127.0.0.1:65581",
            manager_pub="tcp://127.0.0.1:65582",
            rpc_timeout_ms=2000,
            timezone="America/Chicago",
            rcvhwm=1000,
            write_every_s=1.0,
            buffer_max_messages=1000,
            flush_every_n=10,
            flush_every_s=1.0,
            disabled_devices=[],
            event_log_mode="all",
        )

    def test_ingest_schema_isolates_and_names_bad_device(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "s.h5", "w") as h5:
                grp = h5.require_group("telemetry")
                datasets: dict = {}
                errors: list = []
                schema = {
                    "devices": [
                        {
                            "device_id": "good",
                            "signals": ["v"],
                            "dtypes": ["float64"],
                            "units": [""],
                        },
                        {
                            "device_id": "bad",
                            "signals": ["v"],
                            "dtypes": ["not_a_dtype"],
                            "units": [""],
                        },
                    ]
                }
                _ingest_schema(
                    schema,
                    grp,
                    datasets,
                    on_error=lambda did, exc: errors.append((did, str(exc))),
                )
                self.assertIn("good", datasets)  # good device unaffected
                self.assertNotIn("bad", datasets)  # bad device skipped
                self.assertEqual([e[0] for e in errors], ["bad"])  # named

    def test_ingest_process_schema_isolates_and_names_bad_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with h5py.File(Path(td) / "p.h5", "w") as h5:
                grp = h5.require_group("process_telemetry")
                datasets: dict = {}
                device_map: dict = {}
                errors: list = []
                schema = {
                    "processes": [
                        {
                            "process_id": "pgood",
                            "signals": ["v"],
                            "dtypes": ["float64"],
                            "units": [""],
                        },
                        {
                            "process_id": "pbad",
                            "signals": ["v"],
                            "dtypes": ["nope"],
                            "units": [""],
                        },
                    ]
                }
                seen = _ingest_process_schema(
                    schema,
                    grp,
                    datasets,
                    device_map,
                    on_error=lambda pid, exc: errors.append((pid, str(exc))),
                )
                self.assertIn("pgood", datasets)
                self.assertNotIn("pbad", datasets)
                self.assertEqual([e[0] for e in errors], ["pbad"])
                self.assertIn("pgood", seen)

    def test_telemetry_write_error_isolated_and_named(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            w = self._make_writer(str(root))
            published: list = []
            w._publish_process_event = (  # type: ignore[method-assign]  # noqa: SLF001
                lambda **kw: published.append(kw) or True
            )
            with h5py.File(root / "w.h5", "w") as h5:
                meta = w._build_measurement_metadata(  # noqa: SLF001
                    profile_id=None, values=None, require_profile=False
                )
                w._configure_active_file(  # noqa: SLF001
                    h5,
                    write_every_s=1.0,
                    load_manager_state=False,
                    measurement_meta=meta,
                )
                # Two devices sharing the write path; both datasets pre-created.
                _ingest_schema(
                    {
                        "devices": [
                            {
                                "device_id": "devok",
                                "signals": ["v"],
                                "dtypes": ["float64"],
                                "units": [""],
                            },
                            {
                                "device_id": "devbad",
                                "signals": ["v"],
                                "dtypes": ["float64"],
                                "units": [""],
                            },
                        ]
                    },
                    w._telemetry_group,  # noqa: SLF001
                    w._datasets,  # noqa: SLF001
                )
                w._device_map = {  # noqa: SLF001
                    "devok": {"signals": ["v"], "dtypes": ["float64"], "units": [""]},
                    "devbad": {"signals": ["v"], "dtypes": ["float64"], "units": [""]},
                }

                # Make coercion raise only for devbad's sentinel value.
                real = hdf_writer_module._convert_value  # noqa: SLF001

                def _flaky(value, dtype_str):
                    if value == "BOOM":
                        raise ValueError("bad value")
                    return real(value, dtype_str)

                rows = [
                    {
                        "device_id": "devbad",
                        "signals": {"v": {"value": "BOOM"}},
                        "ts": {},
                    },
                    {"device_id": "devok", "signals": {"v": {"value": 1.0}}, "ts": {}},
                ]
                with patch.object(hdf_writer_module, "_convert_value", _flaky):
                    w._write_buffered_rows_batch(rows)  # noqa: SLF001

                # Good device written despite the bad one; bad one named.
                self.assertEqual(int(w._datasets["devok"].shape[0]), 1)  # noqa: SLF001
                self.assertEqual(int(w._datasets["devbad"].shape[0]), 0)  # noqa: SLF001
                topics = [kw.get("topic") for kw in published]
                self.assertIn("hdf.telemetry_write_error", topics)
                evt = next(
                    kw
                    for kw in published
                    if kw.get("topic") == "hdf.telemetry_write_error"
                )
                self.assertEqual(evt["payload"]["device_id"], "devbad")


if __name__ == "__main__":
    unittest.main()
