# CeNTREX DAQ Protocol (ZMQ)

## Overview
Topics are published over PUB/SUB. Payloads are JSON and include `version` where noted.

For Python automation against this protocol (without FastAPI), use:

- `docs/python_client_sdk.md`
- `experiment_control.client.StackClient`

## Driver RPC actions (REQ/REP)

### `capabilities`
Request:
- `{"id": 1, "action": "capabilities", "params": {}}`

Response:
- `{"id": 1, "status": "OK", "result": {"version": 1, "members": [...]}}`

Member schema (each entry in `members`):
- `name`: str
- `kind`: "method" | "property" | "attribute"
- `readable`: bool
- `settable`: bool
- `value_annotation`: str | null
- `doc`: str | null
- `params`: list | null (list of `{name, kind, required, default, annotation}`)
- `return_annotation`: str | null
- `source`: "device" | "stream"

### `get`
Request:
- `{"id": 10, "action": "get", "params": {"name": "temperature"}}`

Response:
- `{"id": 10, "status": "OK", "result": <jsonable value>}`

### `set`
Request:
- `{"id": 11, "action": "set", "params": {"name": "mode", "value": "fast"}}`

Response:
- `{"id": 11, "status": "OK", "result": null}`

### `refresh_capabilities`
Request:
- `{"id": 12, "action": "refresh_capabilities", "params": {}}`

Response:
- `{"id": 12, "status": "OK", "result": {"version": 1, "members": [...]}}`

### `identity`
Request:
- `{"id": 13, "action": "identity", "params": {}}`

Response:
- `{"id": 13, "status": "OK", "result": {"model": "...", "serial_number": "...", "...": "..."}}`
- `{"id": 13, "status": "ERROR", "error_code": "identity_not_supported", "error": "identity not supported"}`

## DeviceRouter external RPC (ROUTER)

Canonical manager/process request namespaces:
- `manager.processes.*` for process control + process RPC forwarding
- `manager.info.*`, `manager.control.*`, `manager.logs.*`, `manager.commands.*`
- `manager.interceptors.*` for interceptor route registration/listing

### `command`
Request:
- `{"type": "command", "device_id": "hv", "action": "enable_output", "params": {"enabled": true}, "request_id": "optional", "caller_process_id": "optional", "source_kind": "optional", "source_id": "optional"}`

Notes:
- `source_kind` / `source_id` are forwarded into `manager.command` events for provenance.
- Built-in clients set defaults:
  - FastAPI device endpoints: `source_kind=webui`, `source_id=fastapi` (overridable with `x-ec-source-kind` / `x-ec-source-id` headers)
  - TUI device commands: `source_kind=tui`, `source_id=manager_tui`
  - Managed processes using `ManagerClient.call` for `type=command` and `type=manager.processes.rpc`: `source_kind=process`, `source_id=<process_id>` plus `caller_process_id=<process_id>` (so the manager's "Command failed" log names the calling process)

Response (pass-through from driver — `id` is the manager's internal RPC sequence number):
- `{"id": <int>, "status": "OK", "result": ...}`
- `{"id": <int>, "status": "ERROR", "error": "...", "error_code": "..."}`

Driver `error_code`s for mistakes by the caller (these do not mark the device unhealthy):
- `unknown_command`: no such command (or a private `_name`).
- `bad_parameters`: the parameters don't match the command, e.g. `"Bad parameters for command 'set_frequency_hz': unexpected parameter 'freq_hz' (did you mean 'frequency_hz'?); accepted parameters: frequency_hz"`, a missing required argument, or a value of the wrong type.
- `command_not_allowed`: the command exists but may not be called over RPC (`connect`/`disconnect`; use `device.connect`/`device.disconnect`).
- `result_not_serializable`: the command ran but its result can't be sent as JSON (a numpy array: use its `stream__<method>`).

Response (manager-level early return — device unknown or driver stopped):
- `{"ok": false, "error": "Unknown device_id 'foo'"}`
- `{"ok": false, "error": "driver not running"}`

Response (interceptor blocked):
- `{"ok": false, "error": {"kind": "command_interceptor", "code": "INTERCEPTOR_REJECTED", ...}}`

### `manager.devices.list`
Request:
- `{"type": "manager.devices.list"}`

Response:
- `{"ok": true, "devices": [{"device_id": "hv", "registered": true, "...": "..."}]}`

### `device.get_status`
Request:
- `{"type": "device.get_status", "device_id": "hv"}`

Response:
- `{"ok": true, "result": {"device_id": "hv", "liveness": "ONLINE", "...": "..."}}`
- Result shape is a single device's status snapshot — same per-item shape as `device.list_status` below.
- Federated (mirrored) devices return the federation hub's snapshot.

### `device.list_status`
Request:
- `{"type": "device.list_status"}`

Response:
- `{"ok": true, "result": [{"device_id": "hv", "liveness": "ONLINE", "...": "..."}]}`

Each entry includes `effective_rpc_timeout_ms`, the timeout that clients should
allow for a command to that device. It is the manager device RPC timeout for a
local device and the owning federation peer's `rpc_timeout_ms` for a mirror.

### `device.config.get`
Request:
- `{"type": "device.config.get", "device_id": "hv", "redact_sensitive": true}`

Response:
- With `redact_sensitive: true`, the result includes structured `driver` and `init_kwargs`
  fields, recursively redacts secret-bearing keys, and omits the raw `yaml_text`.
- Without that flag, the existing full device-config payload is preserved for trusted internal
  consumers.

### `manager.telemetry.snapshot`
Request:
- `{"type": "manager.telemetry.snapshot"}`

Response:
- `{"ok": true, "result": {"generated_ts": {...}, "devices": {"hv": {"voltage": {...}}}}}`

### `manager.telemetry.get`
Request:
- `{"type": "manager.telemetry.get", "device_id": "hv"}`

Response:
- `{"ok": true, "telemetry": {"voltage": {...}}}`

### `manager.telemetry.schema.list` (action-routed)
Request:
- `{"action": "manager.telemetry.schema.list"}`

Response:
- `{"ok": true, "result": {"schema_version": 1, "devices": [{"device_id": "hv", "signals": [...]}]}}`

### `manager.processes.rpc.advertise`
Request:
- `{"type": "manager.processes.rpc.advertise", "process_id": "sequencer", "rpc_endpoint": "tcp://127.0.0.1:7001"}`

Response:
- `{"ok": true, "result": {"process_id": "sequencer"}}`

### `manager.processes.rpc`
Request:
- `{"type": "manager.processes.rpc", "process_id": "sequencer", "request": {...}}`

Response:
- `{"ok": true, "result": ...}` or `{"ok": false, "error": {...}}`
- Routing failures carry a `code` and a human-readable `message` naming the
  process: `unknown_process` (not registered), `process_not_running`,
  `process_rpc_not_ready`.

### `manager.processes.list`
Request:
- `{"type": "manager.processes.list"}`

Response:
- `{"ok": true, "result": [{"process_id": "sequencer", "state": "RUNNING", "...": "..."}]}`

### `manager.processes.get`
Request:
- `{"type": "manager.processes.get", "process_id": "sequencer"}`

Response:
- `{"ok": true, "result": {"process_id": "sequencer", "state": "RUNNING", "...": "..."}}`

### `manager.processes.config.get`
Request:
- `{"type": "manager.processes.config.get", "process_id": "sequencer"}`

Response:
- `{"ok": true, "result": {"version": 1, "process_id": "sequencer", "launch": {...}, "init_kwargs": {...}, "...": "..."}}`
- Constructor secrets are recursively redacted. Environment variable names are returned but
  all environment values are redacted. For explicit command processes, only the executable is
  returned; arguments are redacted because positional arguments may contain credentials.
- Federated processes return `process_config_unavailable`; process configuration is not mirrored.

### `manager.processes.start` / `manager.processes.stop` / `manager.processes.restart`
Request:
- `{"type": "manager.processes.start", "process_id": "sequencer"}`
- `{"type": "manager.processes.stop", "process_id": "sequencer"}`
- `{"type": "manager.processes.restart", "process_id": "sequencer"}`

Response:
- `{"ok": true, "result": {"process_id": "sequencer"}}`

### `process.capabilities` (`manager.processes.rpc.request` payload)
Request:
- `{"type": "process.capabilities"}`

Response:
- `{"ok": true, "result": {"version": 1, "members": [...]}}`

### `router.stats` (`manager.processes.rpc.request` payload to `device_router`)
Request envelope:
- `{"type": "manager.processes.rpc", "process_id": "device_router", "request": {"type": "router.stats"}}`

Response highlights:
- queue depths/maxes for manager/process/device/mirrored workers
- bounded reply queue stats
- inflight counters (`inflight`, `inflight_max`, `inflight_rejected`)
- overload reject counters per bucket

### `manager.events.publish`
Request:
- `{"type": "manager.events.publish", "topic": "manager.watchdog.triggered", "payload": {...}}`

Response:
- `{"ok": true, "result": {"status": "published"}}`

### `manager.logs.publish`
Request:
- `{"type": "manager.logs.publish", "payload": {"severity": "error", "topic": "sequencer", "message": "..."}}`

Response:
- `{"ok": true, "result": {"status": "published", "entry": {...}}}`

### `manager.logs.tail`
Request:
- `{"type": "manager.logs.tail", "params": {"limit": 200}}`
- Optional filters in `params`:
  - `since_t_mono`: float
  - `severity_min`: str (`debug|info|warning|error|critical`)
  - `severity`: str or list[str]
  - `source_kind`: str or list[str]
  - `device_ids`: str or list[str]
  - `process_ids`: str or list[str]
  - `source_ids`: str or list[str]
  - `topic_contains`: str
  - `text_contains`: str

Response:
- `{"ok": true, "result": {"entries": [...], "count": 200, "total_matched": 740, "limit": 200, "latest_t_mono": 123456.7}}`

### `manager.commands.journal.status`
Request:
- `{"type": "manager.commands.journal.status"}`

Response:
- `{"ok": true, "result": {"enabled": false, "path": ".state/instance/command_journal.sqlite3", "start_error": null}}`
- `{"ok": true, "result": {"enabled": true, "path": "...", "queue_depth": 0, "written": 42, "dropped": 0, "write_errors": 0, "...": "see status payload"}}`

Notes:
- Journaled command events skip high-volume acquisition actions with prefixes
  `stream__` and `telemetry__`.
- Journaled command events also skip `process.capabilities`.
- Process commands are journaled with `device_id="process:<process_id>"`.

### `manager.commands.journal.tail`
Request:
- `{"type": "manager.commands.journal.tail", "params": {"limit": 200}}`
- Optional filters in `params`:
  - `since_t_wall`: float
  - `ok`: bool
  - `device_ids`: str or list[str]
  - `actions`: str or list[str]
  - `source_kind`: str or list[str]
  - `source_ids`: str or list[str]

Response:
- `{"ok": true, "result": {"entries": [...], "count": 200, "total_matched": 740, "limit": 200, "latest_id": 1234}}`
- `{"ok": false, "error": {"code": "journal_disabled"}}`

### `manager.info.identity`
Request:
- `{"type": "manager.info.identity"}`

Response:
- `{"ok": true, "result": {"version": 1, "instance_id": "laser-lock-1", "started_ts": {"t_wall": 1700000000.0, "t_mono": 12345.6}, "lock_status": {...}, "lock_effective_status": "active", "process_guard": {...}, "cache_bounds": {"telemetry_max_devices": 4096, "telemetry_max_signals_per_device": 4096, "chunk_max_devices": 4096, "chunk_max_streams_per_device": 2048}, "cache_stats": {"telemetry_devices": 12, "chunk_devices": 3, "telemetry_evicted_devices": 0, "telemetry_evicted_signals": 0, "chunk_evicted_devices": 0, "chunk_evicted_streams": 0}}}`

### `device.connect`
Request:
- `{"type": "device.connect", "device_id": "dummy1"}`

Response:
- `{"ok": true, "result": {"status": "OK", "result": null}}`
- `{"ok": true, "result": {"status": "OK", "result": null, "already_connected": true}}` (driver was already connected; `connect_check.identity` if enabled has passed)
- `{"ok": false, "error": {"code": "connect_check_failed", "message": "...", "details": {"expected": {...}, "actual": {...}, "mismatch": {...}}}}`

Notes:
- If device config has `connect_check.enabled: true`, manager runs a post-connect
  driver `identity` RPC and compares configured identity fields.
- Default failure policy is disconnect (`connect_check.on_fail: disconnect`).
- `connect_check.on_fail: keep_connected` keeps the link up but `device.connect`
  still reports `ok=false` with `code=connect_check_failed`.
- `device.connect` is idempotent: if the driver returns `error_code: already_connected`,
  the manager treats it as success, still runs `connect_check.identity` when enabled,
  and the response gains `already_connected: true`.

### `device.metadata.get`
Request:
- `{"type": "device.metadata.get", "device_id": "trace1"}`

Response:
- `{"ok": true, "result": {"device_id": "trace1", "revision": 2, "base": {"device_metadata": {...}, "stream_metadata": {...}}, "overrides": {"device_metadata": {...}, "stream_metadata": {...}}, "effective": {"device_metadata": {...}, "stream_metadata": {...}}}}`

### `device.metadata.set`
Request:
- `{"type": "device.metadata.set", "device_id": "trace1", "params": {"mode": "merge", "device_metadata": {"location": "bench_b"}, "stream_metadata": {"trace": {"active_channels": ["A", "B"]}}}}`
- `{"type": "device.metadata.set", "device_id": "trace1", "params": {"mode": "replace", "stream_metadata": {"trace": {"gain": 2.0}}}}`

Notes:
- `mode`: `merge` (default) or `replace`
- runtime overrides apply only to local devices
- successful updates republish `manager.device_config`

Response:
- `{"ok": true, "result": {"changed": true, "mode": "merge", "revision": 3, "...": "same shape as device.metadata.get"}}`

### `device.metadata.clear`
Request:
- `{"type": "device.metadata.clear", "device_id": "trace1"}`
- `{"type": "device.metadata.clear", "device_id": "trace1", "params": {"scope": "stream"}}`

Notes:
- `scope`: `all` (default), `device`, or `stream`

Response:
- `{"ok": true, "result": {"changed": true, "scope": "stream", "revision": 4, "...": "same shape as device.metadata.get"}}`

### `manager.control.cleanup_orphans`
Request:
- `{"type": "manager.control.cleanup_orphans"}`
- `{"type": "manager.control.cleanup_orphans", "params": {"dry_run": true, "stale_only": true, "timeout_s": 2.0}}`

Response:
- `{"ok": true, "result": {"instance_id": "laser-lock-1", "dry_run": true, "stale_only": true, "matched": 2, "terminated": [], "failed": [], "skipped_live_parent": [1234], "candidates": [4567]}}`

### `manager.interceptors.register`
Request:
- `{"type": "manager.interceptors.register", "process_id": "interlock", "routes": [{"device_id": "hv", "action": "enable_output"}], "replace": true}`

Response:
- `{"ok": true, "result": {"routes": [...]}}`

The DeviceRouter answers this on the public port but passes it to the manager,
which stores the routes (with their order) and must know the `process_id`; the
router then applies the manager's routes. `manager.interceptors.unregister`
works the same way. Because the manager holds the routes, a DeviceRouter that
the manager restarts gets them back (see `manager.router.state`).

### `manager.router.state`
Internal, used by the DeviceRouter at start, before it opens its public port.
If it cannot load this state, it fails to start and the manager restarts it,
rather than route commands without their interceptors.

Request:
- `{"type": "manager.router.state"}`

Response:
- `{"ok": true, "result": {"devices": [{"device_id": "hv", "state": "RUNNING", "rpc_endpoint": "tcp://..."}], "processes": [{"process_id": "interlock", "state": "RUNNING", "rpc_endpoint": "tcp://..."}], "interceptor_routes": [...]}}`
- A driver's `rpc_endpoint` is `null` unless its process is `RUNNING`.

### `manager.interceptors.list`
Request:
- `{"type": "manager.interceptors.list"}`

Response:
- `{"ok": true, "result": {"routes": [...]}}`

## Router → interceptor RPC (`manager.processes.rpc.request` payload)

### `command_interceptor.check`
Request:
- `{"type": "command_interceptor.check", "command": {"device_id": "hv", "action": "enable_output", "params": {"enabled": true}}, "meta": {"request_id": "optional", "caller_process_id": "optional", "t_mono": 12345.67}}`

Response (allow):
- `{"ok": true, "allow": true}`

Response (allow + transform):
- `{"ok": true, "allow": true, "command": {"device_id": "hv", "action": "set_voltage", "params": {"voltage": 5000.0}}, "interceptor_id": "hv_safety", "rule": "clamp_hv_setpoint_max", "note": "transformed"}`

Response (reject):
- `{"ok": true, "allow": false, "interceptor_id": "hv_safety", "rule": "block_hv_enable_pressure", "error": {"code": "CONDITION_FAILED", "message": "...", "details": {...}}}`

## Interlock process RPC (`manager.processes.rpc.request` payload)

### `interlock.list`
Request:
- `{"type": "interlock.list"}`

Response:
- `{"ok": true, "result": {"interceptors": [...]}}`

### `interlock.status`
Request:
- `{"type": "interlock.status"}`

Response:
- `{"ok": true, "result": {"interceptors": [{"interceptor_id": "hv_safety", "enabled": true, "rule_count": 2, "enabled_rule_count": 2, "rules": [{"rule_id": "r0", "name": "...", "enabled": true, "match": {"device_id": "hv", "action": "enable_output"}, "telemetry": [...], "on_block": {"code": "...", "message": "..."}, "has_allow_transform": false}]}]}}`

### `interlock.load`
Request (from path):
- `{"type": "interlock.load", "params": {"path": "path/to/rules.yaml", "replace": true, "enable": true}}`

Request (from text):
- `{"type": "interlock.load", "params": {"text": "...yaml...", "replace": true, "enable": true, "source": "optional-label"}}`

Response:
- `{"ok": true, "result": {"interceptor_id": "hv_safety", "enabled": true}}`

### `interlock.enable` / `interlock.disable`
Request:
- `{"type": "interlock.enable", "params": {"interceptor_id": "hv_safety"}}`
- `{"type": "interlock.disable", "params": {"interceptor_id": "hv_safety"}}`

Response:
- `{"ok": true, "result": {"interceptor_id": "hv_safety", "enabled": true}}`

### `interlock.enable_rule` / `interlock.disable_rule`
Request:
- `{"type": "interlock.enable_rule", "params": {"interceptor_id": "hv_safety", "rule_id": "r0"}}`
- `{"type": "interlock.disable_rule", "params": {"interceptor_id": "hv_safety", "rule_id": "r0"}}`

Response:
- `{"ok": true, "result": {"interceptor_id": "hv_safety", "rule_id": "r0", "enabled": true}}`

### `interlock.enable_all` / `interlock.disable_all`
Request:
- `{"type": "interlock.enable_all"}`
- `{"type": "interlock.disable_all"}`

Response:
- `{"ok": true, "result": {"enabled": true, "count": 2}}`

## Frequency-power follower process RPC (`manager.processes.rpc.request` payload)

This section documents a **process-RPC convention** that consumer processes are expected to implement when they act as frequency-power followers — experiment-control does not ship a follower process. centrex-experimental-stack provides two implementations: `LaserLockFreqNltlPowerFollower` and `frequency_step_guard.py` (the latter exposes these as compatibility aliases for `step_guard.*`).

### `follower.rules`
Request:
- `{"type": "follower.rules"}`

Response:
- `{"ok": true, "result": {"rules": [{"rule_id": "r0", "name": "power_setter_laser_ch1", "enabled": true, "device_id": "SynthHD", "trigger_action": "set_frequency", "trigger_param": "freq_hz", "channel": 1, "min_freq_hz": 1.0, "max_freq_hz": 2.0, "csv_path": "...", "effects": [{"device_id": "SynthHD", "action": "set_power", "param": "dbm", "channel": 1}]}]}}`

### `follower.enable_rule` / `follower.disable_rule`
Request:
- `{"type": "follower.enable_rule", "params": {"rule_id": "r0"}}`
- `{"type": "follower.disable_rule", "params": {"rule_id": "r0"}}`

Response:
- `{"ok": true, "result": {"rule_id": "r0", "enabled": true}}`

## Watchdog process RPC (`manager.processes.rpc.request` payload)

### `watchdog.status`
Request:
- `{"type": "watchdog.status"}`

Response:
- `{"ok": true, "result": {"watchdogs": [...]}}`
- Each rule includes static configuration (`severity`, `condition`, `telemetry`,
  `actions`) plus live state:
  - `latched`: bool
  - `alarm`: bool or null before first evaluation
  - `unknown`: bool or null before first evaluation
  - `snapshot`: latest telemetry snapshot dict or null before first evaluation
  - `last_evaluated_mono`: monotonic timestamp or null before first evaluation
  - `stable_since_mono`, `last_trigger_mono`: monotonic timestamps or null

### `watchdog.clear_latch`
Request:
- `{"type": "watchdog.clear_latch", "params": {"rule": "vacuum_high_hv_off", "watchdog_id": "vacuum_watchdog"}}`
- `{"type": "watchdog.clear_latch", "params": {"all": true}}`

Response:
- `{"ok": true, "result": {"cleared": [{"watchdog_id": "...", "rule": "...", "previous_latched": true, "previous_armed": true}, ...]}}` (when `params.all=true`)
- `{"ok": true, "result": {"watchdog_id": "...", "rule": "...", "previous_latched": true, "previous_armed": true}}` (when scoped by `watchdog_id` or unscoped single-rule clear)

### `watchdog.enable` / `watchdog.disable`
Request:
- `{"type": "watchdog.enable", "params": {"watchdog_id": "vacuum_watchdog"}}`
- `{"type": "watchdog.disable", "params": {"watchdog_id": "vacuum_watchdog"}}`

Response:
- `{"ok": true, "result": {"watchdog_id": "vacuum_watchdog", "enabled": true}}`

### `watchdog.enable_all` / `watchdog.disable_all`
Request:
- `{"type": "watchdog.enable_all"}`
- `{"type": "watchdog.disable_all"}`

Response:
- `{"ok": true, "result": {"enabled": true, "count": 2}}`

## Influx writer process RPC (`manager.processes.rpc.request` payload)

For writer data model/config details, see `docs/influx_writer.md`.

### `influx.status`
Request:
- `{"type": "influx.status"}`

Response:
- `{"ok": true, "result": {"enabled": true, "instance_id": "laser-lock-1", "queue_depth": 0, "counters": {"points_written": 1234, "write_errors": 0}}}`

### `influx.enable` / `influx.disable`
Request:
- `{"type": "influx.enable"}`
- `{"type": "influx.disable"}`

Response:
- `{"ok": true, "result": {"enabled": true}}`

### `influx.flush`
Request:
- `{"type": "influx.flush"}`

Response:
- `{"ok": true, "result": {"queue_depth": 0}}`

### `influx.devices.get`
Request:
- `{"type": "influx.devices.get"}`

Response:
- `{"ok": true, "result": {"disabled_devices": ["device_a"]}}`

### `influx.devices.enable` / `influx.devices.disable`
Request:
- `{"type": "influx.devices.enable", "params": {"device_id": "device_a"}}`
- `{"type": "influx.devices.enable", "params": {"device_ids": ["device_a", "device_b"]}}`
- `{"type": "influx.devices.disable", "params": {"device_id": "device_a"}}`
- `{"type": "influx.devices.disable", "params": {"device_ids": ["device_a", "device_b"]}}`
- Both actions accept either `device_id` (single string) or `device_ids` (list of strings). When both are present, `device_ids` wins.

Response:
- `{"ok": true, "result": {"disabled_devices": []}}`

## Sequencer process RPC (`manager.processes.rpc.request` payload)

### `sequencer.validate`
Request (from path):
- `{"type": "sequencer.validate", "params": {"path": "path/to/sequence.yaml"}}`

Request (from text):
- `{"type": "sequencer.validate", "params": {"text": "...yaml..."}}`

Response:
- `{"ok": true, "result": {"valid": true, "diagnostics": []}}`
- `{"ok": true, "result": {"valid": false, "diagnostics": [{"severity": "error", "message": "...", "line": 12, "column": 5, "source": "yaml"}]}}`
- `{"ok": true, "result": {"valid": true, "diagnostics": [{"severity": "warning", "message": "steps[0].if.condition.and: 'and' has only one clause; consider removing the wrapper", "line": null, "column": null, "source": "sequencer.condition"}]}}`

### `sequencer.preflight`
Runs runtime-oriented checks without loading/executing the sequence.

Request (from path):
- `{"type": "sequencer.preflight", "params": {"path": "path/to/sequence.yaml"}}`

Request (from text):
- `{"type": "sequencer.preflight", "params": {"text": "...yaml..."}}`

Response:
- `{"ok": true, "result": {"valid": true, "diagnostics": [], "summary": {"errors": 0, "warnings": 0, "infos": 0}}}`
- `{"ok": true, "result": {"valid": false, "diagnostics": [{"severity": "error", "code": "unknown_action", "path": "steps[0].call.action", "message": "...", "line": null, "column": null, "source": "sequencer.preflight", "details": {"device_id": "laser", "action": "set_frequency_hz"}}], "summary": {"errors": 1, "warnings": 0, "infos": 0}}}`

Notes:
- `sequencer.validate` remains structural/DSL validation only.
- `sequencer.preflight` adds live manager/device checks (for example device existence, action/member/stream/signal references).

### `sequencer.load`
Request:
- `{"type": "sequencer.load", "params": {"path": "path/to/sequence.yaml"}}`
- `{"type": "sequencer.load", "params": {"text": "...yaml..."}}`

Response:
- `{"ok": true, "result": {"status": "loaded"}}`
- `{"ok": false, "error": {"code": "invalid_sequence", "message": "...", "diagnostics": [...]}}`

### `sequencer.start` / `sequencer.pause` / `sequencer.resume` / `sequencer.stop`
Request:
- `{"type": "sequencer.start"}`
- `{"type": "sequencer.start", "params": {"sequence_id": "main", "repeat_count": 5, "continuous": false, "vars_override": {"port": 3}, "adaptive": {"scan_1": {"mode": "warm_start"}}}}`
- `{"type": "sequencer.pause"}`
- `{"type": "sequencer.pause", "params": {"reason": "Detection 1 lock dropped", "source": "watchdog", "trigger": {"watchdog_id": "linien_detection-1_lock", "rule": "detection-1_lock_fault", "severity": "critical", "trip_id": "..."}}}`
- `{"type": "sequencer.resume", "params": {"source": "operator"}}`
- `{"type": "sequencer.stop", "params": {"reason": "...", "source": "operator"}}`

Response:
- `{"ok": true, "result": {"status": "running" | "pause_requested" | "stop_requested"}}`
- `reason`, `source` and `trigger` are optional and only describe the request: they are shown with the pause (`status.pause`) and recorded in the run's events. Without `source` the pause is shown as "Paused by unknown". The UI sends `"operator"`, the Python client (`client.sequencer.pause/resume/stop`) `"client"` unless told otherwise, the watchdog `"watchdog"` (see `docs/watchdog.md`), and a `pause:` step pauses with source `"sequence"` and its own `reason`. A pause event is a warning when it was automatic (source `"watchdog"` or a `trigger` given) and info otherwise.

### `sequencer.run_events`
Request:
- `{"type": "sequencer.run_events"}`

Response:
- `{"ok": true, "result": {"run_id": 7, "seq": 42, "dropped": 0, "events": [{"severity": "warning", "kind": "pause", "message": "Paused by watchdog: Detection 1 lock dropped", "source": "watchdog", "trigger": {...}, "step": {"kind": "call", "summary": "...", "path": "steps[0].try.do[3]", "line": 92, "branch": null}, "elapsed_s": 81.2, "last_elapsed_s": 81.2, "count": 1}]}}`
- Events of the current (or last) run, oldest first: `pause`, `resume`, `stop`, `step_failed`, `cleanup_failed`, `external_fault`, and `log` (a warning/error another process logged while the run was going; its `step` is the step running at the time, not necessarily the cause). Consecutive repeats are counted in `count`; at most 200 are kept (`dropped` counts the rest). Cleared when a run starts. `seq` changes whenever the list does; `sequencer.status.run_events.seq` tells pollers when to refetch.

### `sequencer.resolve_vars`
Request:
- `{"type": "sequencer.resolve_vars", "params": {"text": "<sequence yaml>", "vars_override": {"n_steps": 11}, "expressions": ["${sweep_start_hz}", "${freq_hz * 2}"]}}`
- All params are optional. Without `text` the loaded sequence's vars are used. Only the top-level `vars` block is read, so the rest of the YAML may be incomplete; the UI sends just that block, since parsing a long sequence would hold up the sequencer. Expressions are evaluated as the runtime sees them, after YAML decoding (escapes, folded lines).

Response:
- `{"ok": true, "result": {"vars": {"n_steps": 11, "sweep_start_hz": 995000000.0}, "base_vars": {"n_steps": 30, "sweep_start_hz": 985500000.0}, "formulas": {"sweep_start_hz": "${freq_center_hz - 0.5 * sweep_step_hz * (n_steps - 1)}"}, "derived": ["sweep_start_hz"], "overridden": ["n_steps"], "unknown_overrides": [], "runtime_vars": {}, "errors": {}, "expressions": {"${sweep_start_hz}": {"ok": true, "value": 995000000.0}, "${freq_hz * 2}": {"ok": false, "runtime": true, "names": ["freq_hz"]}}}}`
- `vars` are resolved the same way as on start (vars referring to other vars, overrides applied). `base_vars` holds the values without overrides for the vars the overrides changed. `derived` vars contain `${...}`; their text is in `formulas` (JSON for a list or dict). A var that reads a name only set while running (`label: run_${i}`, used inside `for i`) stays unresolved and is listed in `runtime_vars` with that name; `errors` has the message for each other var that could not be resolved. Override keys are trimmed as `sequencer.start` does.
- Each expression is evaluated against the vars only. One that needs another name (loop variable, `save_as`, `assign`) is `runtime` with the first such name it reads; any other failure gives `{"ok": false, "error": "..."}`.
- YAML that does not parse returns `invalid_yaml`. Read-only: nothing is loaded or changed. The UI uses it for the value chips in the Steps and YAML tabs.

### `sequencer.plan`
Request:
- `{"type": "sequencer.plan", "params": {"vars_override": {"freq_points": 21}}}`
- `vars_override` is optional and only used while idle; names that are not vars of the loaded sequence are ignored (as in `sequencer.resolve_vars`). During a run the run's own vars are used.

Response:
- `{"ok": true, "result": {"run_id": 7, "state": "IDLE", "live": false, "vars_override": {...}, "loaded_source": "...", "loaded_revision": 3, "total_runs": 1678 | null, "certainty": "exact" | "inferred" | "approximate" | "unknown", "unknown_reason": "..." | null, "approximate_reason": "..." | null, "sleep_s": 44.0, "wait_timeout_s": 1110.0 | null, "estimated_s": 512.3 | null, "steps": [{"path": "steps[0].try.do[11]", "line": 154, "source": "scan.yaml", "use_id": null, "kind": "for", "summary": "...", "disabled": false, "count": 1, "certainty": "exact", "note": null, "runs_done": 0, "mean_s": null, "iterations": 11, "iterations_certainty": "inferred", "iterations_note": "..."}, ...]}}`
- `{"ok": false, "error": {"code": "not_loaded" | "invalid_params", "message": "..."}}`
- How often each step of the loaded sequence runs from start to finish, worked out with the progress estimate's walk (see `sequencer.status` `progress`) from the first step. Every step is listed in document order, disabled ones (`count: 0`) and the steps of `use:` sub-sequences (under `<use path>.use.steps[...]`, with `use_id` set and no `line`) included. A sequence used in two places shares its steps, so both get the combined counts.
- `count` is the number of executions. Loop steps (`for`, `repeat`, `while`, `adaptive`) add `iterations`, the total body passes (per run of the loop: `iterations / count`); `sleep` steps add `seconds` and `wait_until` steps `timeout_s` (rendered, or `null`).
- `certainty` says how sure a count is, from best to worst: `exact`; `inferred`, for a loop over a list a call returns (`assign`/`save_as` of a call) where that call was passed exactly one list: one item per entry of that list is assumed (e.g. targets prepared from `freq_grid_hz`), and `note` says so; `approximate`, for both branches of an `if` decided only while running (each counted as if taken), a `while` (counted once) and loops scaled from their first items; `unknown`, where a pass count can't be known before running (an `adaptive` step's trials, a `repeat` count from a call), whose body is counted once. A loop's own pass count has `iterations_certainty` and `iterations_note` (`iterations` is `null` when unknown).
- Totals follow the progress estimate: `total_runs` counts only the longer branch of an undecided `if` and not the operations inside a `parallel` step (both still listed per step); it is `null` with `unknown_reason` when something can't be counted. `sleep_s` sums the sleeps, `wait_timeout_s` the `wait_until` timeouts (the longest the waits can take; `null` if one can't be rendered).
- `runs_done` and `mean_s` come from the current or last run (cleared on load and start); with `repeat`/`continuous` loop modes `runs_done` covers the current (or last) loop, since the plan is one pass of the sequence, while `mean_s` covers the whole run. `estimated_s` is the time the counted steps take at those means (`null` before any step has been measured). While running (`live: true`) and once the rest of the loop can be counted exactly, every `count` becomes runs so far plus runs to come, all `exact`; until then a live `count` is at least `runs_done`. Idle counts are the plan for the given vars and are never raised to the last run's `runs_done`.
- If the walk fails part-way (`unknown_reason` set), the steps it could not count (from the failing step on, and the rest of the outermost loop around it) have `certainty: "unknown"` and a `note` starting `not counted:`; disabled steps stay `exact`. Once a live plan's counts are exact, `unknown_reason` and `approximate_reason` are `null` (they describe the from-start walk, which those counts no longer use), and `sleep_s`, `wait_timeout_s` and `estimated_s` are worked out from the exact counts.
- Read-only. The UI's Timeline tab uses it.

### `sequencer.library.list`
Request:
- `{"type": "sequencer.library.list"}`

Response:
- `{"ok": true, "result": {"configured": true, "manifest_path": "sequences/library.yaml", "description_policy": "warn", "active_sequence_id": "main", "entry_count": 3, "warnings": [], "last_error": null, "entries": [{"id": "main", "path": "sequences/main.yaml", "source": "explicit", "label": "Main", "description": "...", "tags": [], "editable_vars": [], "vars": ["port"], "use_ids": ["fragments.wait"], "has_form": false}]}}`

### `sequencer.library.reload`
Request:
- `{"type": "sequencer.library.reload"}`

Response:
- `{"ok": true, "result": {...same shape as sequencer.library.list...}}`
- `{"ok": false, "error": {"code": "library_not_configured" | "library_reload_failed", "message": "..."}}`

### `sequencer.library.form`
Request:
- `{"type": "sequencer.library.form", "params": {"sequence_id": "scan"}}`

Response:
- `{"ok": true, "result": {"sequence_id": "scan", "label": "Scan", "form": {...}, "vars": {...}}}`: the entry's `form:` block and `vars` as written, without loading it (`docs/sequencer_run_form.md`).
- `{"ok": false, "error": {"code": "missing_sequence_id" | "library_not_configured" | "unknown_sequence_id" | "no_form", "message": "..."}}`
- Read-only. The UI's Forms menu uses it, then starts with `sequencer.start` `sequence_id`, which loads the entry.

### `sequencer.library.load`
Request:
- `{"type": "sequencer.library.load", "params": {"sequence_id": "main"}}`

Response:
- `{"ok": true, "result": {"status": "loaded", "active_sequence_id": "main"}}`
- `{"ok": false, "error": {"code": "missing_sequence_id" | "unknown_sequence_id" | "load_failed", "message": "..."}}`

### `sequencer.status`
Request:
- `{"type": "sequencer.status"}`

Response:
- `{"ok": true, "result": {"run_id": 7, "state": "...", "current_step": "...", "loop_mode": "once" | "repeat" | "continuous", "loops_completed": 2, "loops_target": 5 | null, "vars": {...}, "vars_override": {...}, "env": {...}, "error": null, "loaded": true, "active_sequence_id": "main" | null, "loaded_source": "...", "loaded_source_kind": "rpc" | "library" | "autoload_path" | null, "loaded_revision": 3, "context_columns": {...} | null, "sequence_library_configured": true | false, "sequence_library_path": "..." | null, "sequence_library_error": "..." | null, "sequence_library_warnings": [...], "progress": {"run_id": 7, "elapsed_s": 12.3, "completed_steps": 42, "total_steps": 100 | null, "total_steps_known": true, "estimate_reason": "..." | null, "approximate": false, "percent": 42.0 | null, "time_percent": 38.5 | null, "eta_s": 19.6 | null, "eta_wall_ts": 1700000000.0 | null, "scope": "run" | "loop", "phase": "run" | "cleanup", "cleanup_completed_steps": 1 | null, "cleanup_total_steps": 3 | null, "current_step_elapsed_s": 0.2 | null, "loop_mode": "repeat", "loops_completed": 2, "loops_target": 5}, "pause": {"reason": "..." | null, "source": "watchdog" | "operator" | "sequence" | "client" | null, "trigger": {...} | null, "elapsed_s": 81.2} | null, "run_events": {"seq": 42, "count": 3, "dropped": 0, "errors": 1, "warnings": 1, "latest": [...]}}}`
- `pause` is set while PAUSED: who paused and why (see `sequencer.pause`). `run_events` summarizes `sequencer.run_events`; refetch that when `seq` changes.
- `loops` lists the loops the run is inside while RUNNING or PAUSED, outermost first: `[{"kind": "for" | "repeat" | "while" | "adaptive", "path": "steps[0].try.do[11]", "line": 154, "source": "...", "summary": "...", "iteration": 6, "count": 11 | null, "vars": ["freq_hz", "freq_step_index"], "values": [{"freq_hz": 1.2e9, "freq_step_index": 0}, ...] | null}]`. `iteration` is the pass in progress (1-based); `count` is `null` for `while` and `adaptive`. `path` matches the step's `sequencer.plan` path, including loops inside a `use:` sub-sequence (`<use path>.use.steps[...]`, with `line` and `source` `null`). A `for` loop adds its bound names and, when it has at most 256 items, their values in the order the loop visits them (a shuffled loop's actual order).
- `progress` is re-estimated during the run from the live execution stack (at most once a second), so loops over values assigned earlier in the run get a total once that value exists. Plain `assign` steps are replayed by the estimate; values that come from calls, `wait_until` samples, or an earlier iteration of an enclosing loop are treated as not yet known. `total_steps` is `null` with `estimate_reason` only when it cannot be counted (an unrenderable `for`, an `adaptive` step). `approximate: true` means the count or time rests on such a not-yet-known value or an assumption, described by `estimate_reason`: a `while` loop that will run (or might) is assumed to run once, the current one to end after its current iteration, an `if` that cannot be decided counts its longer branch (by estimated time), and a loop over thousands of items whose body depends on the item may be scaled from the first items walked.
- `eta_s` sums, over every remaining step execution, that step's mean measured duration (each duration runs from the previous step's finish, so gaps between steps are included). Sleeps use their rendered seconds plus the measured mean overhead of a sleep; other unseen steps fall back to the mean of their kind. It counts down during the in-flight step, is `null` until five steps have finished, and excludes paused time. `time_percent` is `elapsed_s / (elapsed_s + eta_s)` and keeps its last value once a run is stopped; `percent` is step-based. `eta_wall_ts` is the expected wall-clock finish on the sequencer host (`null` unless running).
- With `repeat_count > 1`, later loops are assumed to match the current one. In continuous mode `scope` is `"loop"` and the counts, percentages and ETA describe the current loop.
- `phase: "cleanup"` while `finally` steps run after a stop or error (a stop with no `finally` steps keeps `phase: "run"`): the run's counts and percentages stay where it was interrupted, `eta_s` covers the remaining cleanup, and `cleanup_completed_steps` / `cleanup_total_steps` count the cleanup steps.
- `context_columns` (here and in the `load_ok`/`start` lifecycle payloads) is the effective schema: a declared schema plus `sequencer_run_id: "int64"`, or `null` when the sequence declares none (the HDF writer then infers columns).

### `sequencer.loaded_yaml`
Request:
- `{"type": "sequencer.loaded_yaml"}`

Response:
- `{"ok": true, "result": {"loaded": true, "source": "sequences/main.yaml", "source_kind": "library", "active_sequence_id": "main", "text": "...yaml...", "revision": 3, "run_id": 7 | null}}`
- `revision` (and `loaded_revision` in `sequencer.status`) is a counter, starting at 0, that increments on every successful load of a sequence into the runtime (editor/RPC text, library, autoload or path load, reload). A client compares it with the revision of the text it holds to detect a sequence loaded by someone else.
- `run_id` is the run id of the most recent successful `sequencer.start` of the currently loaded text; `null` until that text is started (loading resets it).

## HDF writer process RPC (`manager.processes.rpc.request` payload)

### `hdf.status`
Request:
- `{"type": "hdf.status"}`

Response:
- `{"ok": true, "result": {"file": "path/to/file.h5" | null, "pending": 0, "dropped": 0, "dropped_events": 0, "event_log_mode": "all" | "failures_only" | "none", "disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...], "measurement_id": "uuid" | null, "measurement_type": "frequency_scan" | null, "measurement_schema_version": 1 | null, "measurement_started_wall_ns": 1730000000000000000 | null, "measurement_ended_wall_ns": 1730000010000000000 | null, "measurement_notes_rows": 0, "measurement_schema_configured": true | false, "measurement_schema_available": true | false, "measurement_schema_path": "path/to/measurement.yaml" | null, "measurement_schema_error": "..." | null, "sequencer_event_rows": 0, "sequencer_yaml_snapshots": 0}}`
- Additional stream-context diagnostics may be present:
  - `stream_pending_context_samples`
  - `stream_context_map_entries` (and compatibility mirror `stream_context_entries`)
  - `context_resolved_exact`
  - `context_late_resolved`
  - `context_written_minus1_missing`
  - `context_evicted_pending_overflow`
  - `context_evicted_map_overflow`
  - `stream_buffered[*].pending_context_samples`
  - `stream_buffered[*].context_map_entries`

### `hdf.devices.get`
Request:
- `{"type": "hdf.devices.get"}`

Response:
- `{"ok": true, "result": {"disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...]}}`

### `hdf.devices.disable`
Request:
- `{"type": "hdf.devices.disable", "params": {"device_ids": ["dev1", "dev2"]}}`

Response:
- `{"ok": true, "result": {"changed": [...], "unknown": [...], "disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...]}}`
- `unknown` contains IDs that are not currently known to the writer's device map.

### `hdf.devices.enable`
Request:
- `{"type": "hdf.devices.enable", "params": {"device_ids": ["dev1"]}}`

Response:
- `{"ok": true, "result": {"changed": [...], "unknown": [...], "disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...]}}`

### `hdf.writing.start`
Request:
- `{"type": "hdf.writing.start", "params": {"filename": "run.h5", "disabled_devices": ["dev2"], "measurement_profile": "frequency_scan", "measurement_values": {"measurement_name": "scan-A", "seed1_power_dbm": -5.2}}}`
- All params are optional.
- Filenames without an extension get `.h5` appended (`run` becomes `run.h5`). Existing extensions are preserved, including `.h5`, `.hdf`, and `.hdf5`. This also applies to the writer's configured filename; generated filenames already end in `.h5`.
- If `measurement_schema_path` is configured and successfully loaded in the HDF writer, `measurement_profile` is required.

Response:
- `{"ok": true, "result": {"new_file": "path/to/file.h5", "measurement_id": "uuid", "measurement_type": "frequency_scan", "unknown": [...], "disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...]}}`
- `{"ok": false, "error": {"code": "already_writing", "message": "HDF writer is already writing"}}`
- `{"ok": false, "error": {"code": "invalid_params", "message": "..."}}` (filename empty, `measurement_values` not a dict, etc.)
- `{"ok": false, "error": {"code": "file_exists", "message": "..."}}`
- `{"ok": false, "error": {"code": "start_failed", "message": "..."}}`

### `hdf.writing.stop`
Request:
- `{"type": "hdf.writing.stop"}`

Response:
- `{"ok": true, "result": {"already_stopped": false, "accepted": true, "old_file": "path/to/file.h5", "file_state": "closing", "disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...]}}`
- `{"ok": true, "result": {"already_stopped": true, "old_file": null, "file_state": "idle", "disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...]}}` (no file was open)
- `{"ok": false, "error": {"code": "stop_failed", "message": "..."}}` (synchronous path only, see below)

The stop is **asynchronous**: the reply means the stop was accepted, not that
the file is closed. Closing a large file (final drain, strict-stream
finalization, flush, close) can take tens of seconds, far longer than any RPC
timeout, so it runs on the writer's background thread. See
[Async file operations](#async-file-operations-stop--rotate). A repeated stop
while the first is still closing returns the same `accepted` reply. If the
writer has no running background thread (tests, pre-start), the stop completes
synchronously and the reply has no `accepted` key but includes
`phase_timings_s`.

### `hdf.rotate`
Request:
- `{"type": "hdf.rotate", "params": {"filename": "next_run.h5", "disabled_devices": ["dev2"], "measurement_profile": "frequency_scan", "measurement_values": {"measurement_name": "scan-A", "seed1_power_dbm": -5.2}}}`
- `filename`, `disabled_devices`, `measurement_profile`, and `measurement_values` are optional.
- Filenames without an extension get `.h5` appended; existing extensions are preserved, as for `hdf.writing.start`.
- If `measurement_schema_path` is configured and successfully loaded in the HDF writer, `measurement_profile` is required.

Response:
- `{"ok": true, "result": {"accepted": true, "old_file": "path/to/old.h5", "new_file": "path/to/new.h5", "measurement_id": "uuid", "measurement_type": "frequency_scan", "file_state": "rotating", "unknown": [...], "disabled_devices": [...], "known_devices": [...], "enabled_known_devices": [...]}}`
- `{"ok": false, "error": {"code": "file_exists", "message": "..."}}`
- `{"ok": false, "error": {"code": "rotate_failed", "message": "..."}}` (e.g. missing `measurement_profile`)

When a file is open, the rotate is **asynchronous**. The filename and
measurement parameters are validated before the reply, so these errors still
come back directly. Closing the old file and opening the new one then happens
in the background. Messages that arrive in the meantime are held and replayed
into the new file. If configuring the new file fails, the old file stays
active and `last_file_op` reports `ok: false`. When no file is open, `hdf.rotate`
behaves like `hdf.writing.start` and replies synchronously.

### Async file operations (stop / rotate)

While a stop or rotate is finishing:

- `hdf.status` returns a reduced snapshot with `file_state` set to `"closing"` or
  `"rotating"` and `file_op: {"op", "file", "new_file"?, "started_wall",
  "elapsed_s", "held_messages"}`. It omits the fields that read the file
  itself, such as `stream_buffered` and `measurement_notes_rows`.
- `writing_active` (in status and in process telemetry) **stays true until the
  file is actually closed**, so interlocks that gate reconfiguration on it
  remain in force.
- Only `hdf.status`, `hdf.writing.stop`, `hdf.measurement.schema.get`,
  `hdf.devices.get` and `hdf.processes.get` are served. Every other `hdf.*` RPC
  returns
  `{"ok": false, "error": {"code": "file_op_in_progress", "message": "...", "retry_after_ms": 1000}}`.
- The writer keeps draining its SUB socket. Messages are held (bounded by
  `buffer_max_messages`; overflow drops the oldest and is counted in
  `held_dropped`) and then replayed.

When the op finishes, `file_state` returns to `"idle"` or `"writing"`. The
outcome is available as `hdf.status` → `last_file_op` and is also published as
the `hdf.file_op_done` process event:

- `{"op": "stop"|"rotate", "ok": bool, "file": "old.h5", "new_file"?: "new.h5", "error"?: {"code", "message"}, "started_wall": ..., "duration_s": ..., "phase_timings_s": {"drain": ..., "strict_streams": ..., "flush": ..., "close": ...}, "held_messages": n, "held_dropped": n}`

`hdf.file_op_started` is published when an op is accepted. With the Python
SDK, `ec.hdf.writing_stop(wait=True)` / `ec.hdf.rotate(..., wait=True)` block
until the op finishes (see `HdfAPI.wait_for_file_op`).

### `hdf.measurement.schema.get`
Request:
- `{"type": "hdf.measurement.schema.get"}`

Response:
- `{"ok": true, "result": {"schema": {"version": 1, "profiles": [...], "notes": {"fields": [...]}}, "path": "path/to/measurement.yaml"}}`
- `{"ok": false, "error": {"code": "measurement_schema_not_configured"}}`
- `{"ok": false, "error": {"code": "measurement_schema_unavailable", "message": "..."}}`

### `hdf.measurement.note`
Request:
- `{"type": "hdf.measurement.note", "params": {"author": "alice", "kind": "note", "message": "beam looked stable", "...custom fields...": "..."}}`

Response:
- `{"ok": true, "result": {"index": 0, "t_wall": 1730000000.0, "t_mono": 112233.44, "author": "alice", "kind": "note"}}`
- Note payload is written to `/measurement/notes` with `author`, `kind`, `message`, and extra fields in `payload_json`.

### `process.stop` (common process-internal RPC)
Request:
- `{"type": "process.stop"}`

Notes:
- Send this as the `request` payload inside `manager.processes.rpc`.

Response:
- `{"ok": true, "result": {"status": "stopping"}}`

## Driver -> Manager topics

### `{device_id}/heartbeat`
- Producer: driver
- Consumers: manager, TUI
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `driver_pid`: int
  - `seq`: int
  - `ts`: {`t_wall`: float, `t_mono`: float}
  - `driver_state`: str
  - `device_reachable`: bool
  - `device_state`: str
  - `last_ok_wall`: float | null
  - `last_ok_mono`: float | null
  - `last_error`: str | null
  - `loop_lag_s`: float | null

### `{device_id}/telemetry`
- Producer: driver
- Consumers: manager, TUI
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `seq`: int
  - `ts`: {`t_wall`: float, `t_mono`: float}
  - `signals`: dict of signal → {`value`, `units`, `quality`, `ts`, `error?`}
    - `error` (optional, str): present on BAD signals when the
      cause is a runtime exception from the driver. Truncated to
      ≤200 chars. Absent on OK / MISSING / STALE signals.
  - `call_errors` (optional, dict[str, str]): per-call exception summaries
    keyed by the telemetry call's `method` name. Present iff at least one
    telemetry call raised this tick. Values are `repr(exception)` truncated
    to ≤200 chars. When `read_telemetry` itself raises (rare), the key is
    the synthetic placeholder `"<read_telemetry>"`.

### `{device_id}/chunk_ready`
- Producer: driver
- Consumers: manager
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `stream`: str
  - `descriptor`: {
    - `device_id`: str
    - `stream`: str
    - `shm_name`: str
    - `layout_version`: int
    - `seq`: int
    - `t0_mono_ns`: int
    - `t0_wall_ns`: int
  }

## Manager → external topics

### `manager.telemetry_update`
- Producer: manager
- Consumers: TUI, HDF writer
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `seq`: int
  - `ts`: {`t_wall`, `t_mono`}
  - `signals`: dict of signal → {`value`, `units`, `quality`, `ts`, `error?`}
  - `call_errors` (optional, dict[str, str]): forwarded verbatim from the
    driver's `{device_id}/telemetry` payload when present. See the driver
    topic above for shape/contents.

### `manager.heartbeat`
- Producer: manager
- Consumers: TUI
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `pid`: int
  - `seq`: int
  - `driver_state`: str
  - `device_state`: str
  - `device_reachable`: bool
  - `device_health`: str | null
  - `last_error`: str | null
  - `last_ok_wall`: float | null
  - `last_ok_mono`: float | null
  - `loop_lag_s`: float | null
  - `ts`: {`t_wall`, `t_mono`}

### `manager.chunk_ready`
- Producer: manager
- Consumers: HDF writer, TUI
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `stream`: str
  - `shm_name`: str
  - `layout_version`: int
  - `seq`: int
  - `t0_mono_ns`: int
  - `t0_wall_ns`: int
  - `context_id`: int (optional)
  - `context_fields`: dict (optional)

### `manager.device_config`
- Producer: manager
- Consumers: HDF writer, influx_writer (optional device metadata extraction)
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `yaml_text`: str | null
  - `metadata_revision`: int
  - `device_metadata`: dict
  - `stream_metadata`: dict
  - `connect_check`: dict (`enabled`, `identity`, `on_fail`)
  - `telemetry_calls`: list
  - `stream_calls`: list
  - `run_meta_calls`: list
  - `display_config`: dict containing the driver identity and recursively redacted
    `init_kwargs` for operator UIs

`stream_calls` entries (per device):
- `method`: str
- `kwargs`: dict
- `outputs`: list of:
  - `stream`: str
  - `dtype`: str
  - `shape`: list[int] (required, per-shot)
  - `units`: str | null
  - `description`: str | null
  - `ring_slots`: int
  - `attrs`: dict | null (free-form stream-local metadata)

Metadata behavior:
- `device_metadata` and `stream_metadata` come from the manager device config
  payload (YAML base + optional runtime override RPCs).
- HDF writer does not call device runtime metadata hooks for these fields.
- Stream dataset attr merge precedence:
  - `stream_calls[].outputs[].attrs` + output `units`/`description`
  - then `stream_metadata[stream]` (overrides)
  - then runtime `device.metadata.set` stream overrides (via manager payload)
- HDF writer stores effective config metadata under `/config/<device_id>`:
  - `yaml` (scalar text dataset)
  - `device_metadata_json` (scalar JSON dataset)
  - `stream_metadata_json` (scalar JSON dataset)
  - `run_meta_calls_json` (scalar JSON dataset)

Influx writer (wide mode) also consumes `manager.device_config`:
- Uses `device_metadata[device_type_key]` (default key: `device_type`) to resolve
  measurement names by device type.
- Uses selected device metadata keys (for example `location`) as tags.
- Skips federated mirrors (`source_kind=federated` / `is_remote=true`) so only
  owning instances write their own telemetry.

### `manager.run_metadata`
- Producer: optional (no default manager publisher in current stack)
- Consumers: HDF writer
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `run_metadata`: dict

HDF storage:
- `/run_metadata/<device_id>/json` (scalar JSON dataset)
- Before HDF measurement/file start completes, every enabled local or federated
  device with non-empty `run_meta_calls` must return a valid
  `collect_run_metadata` result.
- Calls run concurrently. Each call uses that device's
  `effective_rpc_timeout_ms` plus a fixed transport allowance.
- A missing/unavailable device, invalid timeout/result, denied federated call,
  or RPC failure aborts start/rotation; a new partial file is not retained and
  an existing file remains active after a failed rotation.
- If any process publishes `manager.run_metadata`, HDF writer also ingests it.

### `manager.telemetry_stale`
- Producer: manager
- Consumers: optional
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `signals`: list[str]
  - `age_s`: float
  - `ts`: {`t_wall`, `t_mono`}

### `manager.stream_analysis.output`
- Producer: stream_analysis process
- Consumers: TUI, web UI, optional dashboards
- Payload (version 1):
  - `workspace_id`: str
  - `output_id`: str
  - `node_id`: str
  - `kind`: `scalar|trace|hist_agg|hist2d|params_map|fit_1d`
  - `channel_index`: int
  - `channel_count`: int
  - `value`: output payload
  - `point_count`: int (optional)
  - `truncated`: bool (optional)
  - Fit outputs include additive `last_fit_attempt_ts_mono` and
    `last_fit_success_ts_mono` fields when a fit has been attempted.

### `manager.process.failed`
- Producer: manager
- Consumers: TUI/logs
- Payload includes `process_id`, `pid`/`last_failure_pid` where known,
  `error` or `termination_reason`, and `ts`.

### `manager.lifecycle.events_dropped`
- Producer: manager
- Consumers: logs/observability
- Payload includes dropped-event counts and reason text when lifecycle/log
  publication backpressure drops events.

### `manager.watchdog.rule_error`
- Producer: watchdog process
- Consumers: logs/observability
- Payload includes `process_id`, `watchdog_id`, `rule`, and `error`.

### `manager.interlock.rule_error`
- Producer: interlock process
- Consumers: logs/observability
- Payload includes `process_id`, `interceptor_id`, `rule`, and `error`.

### `manager.watchdog.action_chain_error`
- Producer: watchdog process
- Consumers: logs/observability
- Payload includes `process_id`, `trip_id`, `watchdog_id`, `rule`, and `error` for
  asynchronous remediation-action failures.

### `manager.command`
- Producer: manager
- Consumers: HDF writer, logs
- Payload (version 1):
  - `version`: int
  - `device_id`: str
  - `action`: str
  - `params_json`: str
  - `ok`: bool
  - `status`: str | null
  - `error`: str | dict | null
  - `result_json`: str
  - `request_id`: any | null (optional)
  - `caller_process_id`: str | null (optional)
  - `source_kind`: str
  - `source_id`: str | null
  - `is_remote_target`: bool
  - `ts`: {`t_wall`, `t_mono`}

### `manager.log`
- Producer: manager
- Consumers: TUI, web UI, HDF writer
- Payload (version 1):
  - `version`: int
  - `severity`: `debug|info|warning|error|critical`
  - `topic`: str
  - `source_kind`: `manager|driver|process`
  - `source_id`: str | null
  - `device_id`: str | null
  - `process_id`: str | null
  - `stream`: `event|stdout|stderr`
  - `message`: str
  - `payload_json`: str
  - `ts`: {`t_wall`, `t_mono`}

### `sequencer.lifecycle`
- Producer: sequencer (via manager event bus)
- Consumers: TUI/logs
- Payload (version 1):
  - `process_id`: str
  - `event`: str
  - `ok`: bool
  - `source`: str
  - `message`: str
  - `payload`: dict (optional)
  - `ts`: {`t_wall`, `t_mono`}
- A successful `start` carries `payload` = {`run_id`, `active_sequence_id`,
  `loaded_source`, `context_columns`, `vars_override`, `vars`}: the
  overrides passed to `sequencer.start` and the vars the run starts with,
  overrides applied and resolved against each other. A var that reads a name
  only defined while running (a loop variable, an `assign`) keeps its
  `${...}` text. The HDF writer stores this payload in its sequencer events,
  so a run's overrides are on record alongside the YAML snapshot (which has
  only the vars as written). A file opened after the run started has neither.

### `sequencer.progress`
- Producer: sequencer (via manager event bus)
- Consumers: optional (dashboards/automation)
- Payload (version 1):
  - `process_id`: str
  - `run_id`: int
  - `state`: str
  - `current_step`: str | null
  - `loop_mode`: `once|repeat|continuous`
  - `loops_completed`: int
  - `loops_target`: int | null
  - `progress`: dict (same shape as `sequencer.status.result.progress`)
  - `ts`: {`t_wall`, `t_mono`}

### `manager.command_interceptor.routes_updated`
- Producer: manager
- Consumers: TUI/logs
- Payload (version 1):
  - `process_id`: str
  - `routes`: list
  - `replace`: bool
  - `ts`: {`t_wall`, `t_mono`}

### `manager.command_interceptor.error`
- Producer: manager
- Consumers: TUI/logs
- Payload:
  - `error`: dict (outer error with `code` = `INTERCEPTOR_*`)
  - `command`: dict

### `manager.command_interceptor.modified`
- Producer: manager
- Consumers: TUI/logs
- Payload:
  - `process_id`: str
  - `interceptor_id`: str | null
  - `rule`: str | null
  - `note`: str | null
  - `before`: dict
  - `after`: dict

### `manager.watchdog.rules_loaded`
- Producer: watchdog (via manager event bus)
- Consumers: TUI/logs
- Payload:
  - `process_id`: str
  - `watchdog_ids`: list[str]
  - `rules`: list

### `manager.watchdog.triggered`
- Producer: watchdog (via manager event bus)
- Consumers: TUI/logs
- Payload:
  - `process_id`, `trip_id`, `watchdog_id`, `rule`
  - `severity`, `message`
  - `alarm`: true
  - `unknown`: bool
  - `snapshot`: dict
  - `timing`: dict

### `manager.watchdog.latched`
- Producer: watchdog (via manager event bus)
- Consumers: TUI/logs
- Payload:
  - `process_id`, `trip_id`, `watchdog_id`, `rule`, `severity`
  - `alarm`, `unknown`

### `manager.watchdog.action_started` / `action_retry` / `action_succeeded` / `action_failed`
- Producer: watchdog (via manager event bus)
- Consumers: TUI/logs
- Shared payload:
  - `process_id`, `trip_id`, `watchdog_id`, `rule`
  - `command`: dict
  - `action_index`, `action_count`
  - `attempt`, `max_attempts`
  - completion events include `duration_ms`
  - retry/failure events include `error`
- `action_retry` means another attempt remains; `action_failed` is terminal for
  that action.
- For compatibility, each `action_started` event is also published under the
  deprecated `manager.watchdog.action_sent` topic with its original payload.
  The alias is not promoted into manager logs.

### `manager.watchdog.action_chain_completed`
- Producer: watchdog (via manager event bus)
- Consumers: TUI/logs
- Payload:
  - `process_id`, `trip_id`, `watchdog_id`, `rule`
  - `success`, `action_count`, `succeeded_actions`, `failed_actions`
  - `duration_ms`, `actions`

### `manager.watchdog.recovered`
- Producer: watchdog (via manager event bus)
- Consumers: TUI/logs
- Payload:
  - `process_id`, `trip_id`, `watchdog_id`, `rule`
  - `alarm: false`, `unknown`, `latched`, `snapshot`, `condition_evaluation`

### `manager.watchdog.latch_cleared`
- Producer: watchdog (via manager event bus)
- Consumers: TUI/logs
- Emitted only when a latch actually changes from set to clear.
- Payload includes `process_id`, `trip_id`, `watchdog_id`, `rule`,
  `previous_latched`, `previous_armed`, `alarm`, and `unknown`.
- The deprecated `manager.watchdog.cleared` alias remains published with its
  original payload for compatibility and is not promoted into manager logs.

### `manager.process.*` / `manager.driver.*`
- Producer: manager
- Consumers: TUI
- Payload (version 1):
  - `version`: int
  - `process_id` or `device_id`
  - `state`, `pid`, `exit_code`, `error`, `ts`

### `manager.process.rpc_update`
- Producer: manager
- Consumers: device_router / TUI
- Payload:
  - `process_id`
  - `rpc_endpoint`
  - `ts`

### `manager.state_machine.transition`
- Producer: state-machine processes (via manager event bus)
- Consumers: TUI/logs
- Payload:
  - `process_id`
  - `from_state`, `to_state`
  - `reason`
  - `metadata` (optional)
  - `ts`

## Versioning
- New fields are additive and backward compatible.
- Increment `version` only for wire format changes.
