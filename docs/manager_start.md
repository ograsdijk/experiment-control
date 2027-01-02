# Manager startup (stack runner)

This project includes a small stack runner that starts a manager, loads device/process specs from YAML, and optionally auto-starts them.

## Quick start

Run with a stack YAML file:

```bash
python -m experiment_control.cli.run_stack path\to\stack.yaml
```

If you installed the CLI entrypoint, you can also use:

```bash
experiment-control-stack path\to\stack.yaml
```

Paths inside the stack YAML are resolved relative to the stack file location.

## FastAPI Gateway Wiring

FastAPI reads manager endpoints from environment variables:

- `EXPERIMENT_CONTROL_ROUTER_RPC` (defaults to `tcp://127.0.0.1:6000`)
- `EXPERIMENT_CONTROL_MANAGER_PUB` (defaults to `tcp://127.0.0.1:6001`)
- `EXPERIMENT_CONTROL_ROUTER_RPC_HINT` (optional remote/public hint endpoint)
- `EXPERIMENT_CONTROL_MANAGER_PUB_HINT` (optional remote/public hint endpoint)
- `EXPERIMENT_CONTROL_INSTANCE_ID` (optional UI/runtime instance hint)
- `EXPERIMENT_CONTROL_RPC_TIMEOUT_MS` (defaults to `2000`)
- `EXPERIMENT_CONTROL_RPC_QUEUE_MAX` (defaults to `1024`)
- `EXPERIMENT_CONTROL_DEVICE_CONNECT_TIMEOUT_MS` (defaults to `30000`)
- `EXPERIMENT_CONTROL_STREAM_MAX_PAYLOAD_POINTS` (defaults to `200000`)
- `EXPERIMENT_CONTROL_STREAM_MAX_RECORD_EVENTS` (defaults to `512`)
- `EXPERIMENT_CONTROL_STREAM_MAX_KEYS` (defaults to `1024`)
- `EXPERIMENT_CONTROL_STREAM_KEY_TTL_S` (defaults to `600`)
- `EXPERIMENT_CONTROL_PROCESS_CACHED_CALLS_JSON` (optional JSON list of cached process RPC targets)

To serve the React UI from FastAPI:

- `EXPERIMENT_CONTROL_SERVE_UI=1`
- `EXPERIMENT_CONTROL_UI_DIST=<path to custom dist>` (optional; defaults to packaged `src/experiment_control/_ui_dist`, then falls back to source-tree `web/react_ui/dist` for development)
- `EXPERIMENT_CONTROL_DEFAULT_PROFILE=<path to profile JSON>` (optional profile served at `/api/ui/default_profile`)
- `EXPERIMENT_CONTROL_EXTRA_UI_JSON=<json list>` (optional extra instance UIs served at `/instance-ui/{slug}/`)

Manager stderr sink environment knobs:

- `MANAGER_LOG_STDERR=1|0` (default `1`)
- `MANAGER_LOG_MIN_LEVEL=debug|info|warning|error|critical` (`run_stack` default `info`)

For the Linien example, use the helper that reads endpoints from `stack.yaml`:

```bash
python examples/linien_cli/run_linien_fastapi.py --stack examples/linien_cli/stack.yaml --host 0.0.0.0 --port 8000
```

Run stack/TUI and FastAPI in separate terminals if you want both UIs/log streams visible at once.

## Federation Design

For multi-instance manager federation (mirroring selected remote devices into a local instance), see:

- `docs/federation.md`

## Composite Device Design

For combining multiple physical devices into one logical telemetry surface (for example, fiber switch + wavemeter), see:

- `docs/composite_devices.md`

## Influx Writer Design

For wide-mode Influx writer behavior and configuration, see:

- `docs/influx_writer.md`

## Python SDK (direct ZMQ)

For scripting against a running stack without FastAPI, see:

- `docs/python_client_sdk.md`

## Stack YAML schema (version 1)

```yaml
version: 1
instance_id: your-instance-id

manager:
  bind_host: 127.0.0.1                # external listener host
  advertise_host: null                # optional remote/public host hint
  external:
    rpc_port: 6000                    # device_router front door
    pub_port: 6001                    # manager PUB (telemetry/log/stream)
  internal_ports:
    registry: 5555
    rpc: 6002                         # manager internal RPC
    heartbeat_base: 6100              # managed-process heartbeat port base
    event_base: 6200                  # managed-process event/data port base
  heartbeat_timeout_s: 3.0
  slow_pump_threshold_s: 1.0          # detailed manager.pump_slow diagnostics
  telemetry_stale_s: 10.0
  device_rpc_timeout_ms: 1500
  interceptor_rpc_timeout_ms: 500
  router_manager_worker_queue_max: 8192
  router_process_worker_queue_max: 8192
  router_device_worker_queue_max: 16384
  router_mirrored_worker_queue_max: 8192
  router_reply_queue_max: 32768
  router_inflight_max: 32768
  telemetry_cache_max_devices: 4096
  telemetry_cache_max_signals_per_device: 4096
  chunk_cache_max_devices: 4096
  chunk_cache_max_streams_per_device: 2048
  auto_connect_on_register: true
  command_journal:
    enabled: false
    path: .state/command_journal.sqlite3
    queue_max: 10000
    batch_size: 200
    flush_interval_ms: 200
    retention:
      max_rows: 1000000
      max_age_days: null
  logging:
    enabled: true
    stderr: null                       # optional bool override for MANAGER_LOG_STDERR
    directory: logs                    # resolved relative to stack.yaml
    prefix: manager                     # combined with instance_id in filenames
    min_level: info
    rotation:
      interval: daily                  # UTC day boundary
      max_bytes: 104857600             # additional 100 MiB size boundary
    retention:
      max_age_days: 30
      max_total_bytes: 5368709120      # 5 GiB safety ceiling

devices:
  dirs: [devices]
  files: []
  glob: "*.yaml"

processes:
  dirs: [processes]
  files: []
  glob: "*.yaml"

startup:
  start_devices: true
  start_processes: true
  process_order: [hdf_writer]
  process_exclude: []
  wait_processes_running: true
  connect: null
  wait_for_registered: true
  wait_for_online: true
  timeout_s: 10.0
  poll_ms: 50

tui:
  enabled: false
  ascii_only: false                 # ASCII project indicators for limited terminals
  rpc_timeout_ms: 1500
  snapshot_period_s: 2.0
  startup_delay_s: 1.0
  event_log_max_lines: 10000
  event_log_default_hidden_topics:
    - manager.telemetry_update
    - manager.heartbeat
    - manager.chunk_ready
  event_log_manager_min_severity: warning
  pub_queue_maxsize: 10000
  pub_queue_overflow_policy: drop_newest   # drop_newest | drop_oldest
```

Notes:
- `instance_id` is required. It is the runtime identity used by manager/processes and surfaced in FastAPI/UI.
- `devices.dirs` and `processes.dirs` are searched with `glob` (default `*.yaml`).
- `files` can list explicit YAML paths in addition to `dirs`.
- `process_order` is optional. If omitted, `hdf_writer` is started first if present.
  Listed processes start first in the given order; every other auto-started process is
  appended in sorted order.
- `process_exclude` is optional (default `[]`). It lists process ids that are left out of
  **automatic** startup only:
  - their process YAMLs are still loaded and registered with the manager, so they appear in
    TUI/FastAPI process status and can be started manually later (TUI, UI, or
    `manager.processes.start` / `POST /api/processes/{id}/start`);
  - `process_order` orders the remaining, non-excluded processes;
  - `wait_processes_running` waits only for the non-excluded processes, so an intentionally
    stopped excluded process never causes a startup timeout;
  - unknown ids, duplicate ids, or an id listed in both `process_exclude` and
    `process_order` are config errors.
- If `tui.enabled: true`, the stack runner starts a manager subprocess and runs the TUI in the same terminal.
- The TUI uses Unicode indicators by default. Set `tui.ascii_only: true` for a
  persistent ASCII fallback (including Scheduled Task launches). For one launch,
  pass `--ascii-only` to `experiment_control.cli.run_stack`; `--unicode` forces
  Unicode for that launch. The two flags are mutually exclusive and override the
  YAML setting. ASCII mode covers project-owned status/decorative symbols;
  Textual widget borders remain framework-rendered.
- When the TUI exits, the runner sends `manager.control.shutdown` and then terminates the manager subprocess.
- The TUI uses one resource navigator for devices and managed processes above the inspector.
  It spans the terminal width, grows to a capped height, and scrolls internally when the list
  exceeds that height. Press `/` to search, `u` to show only failures, and `1`/`2`/`3`/`4`
  to switch the selected resource between Overview, Telemetry, Commands, and Config.
- Click a resource-table header to sort the mixed device/process list by that column; click it
  again to reverse the order. The active header shows `▲` or `▼`. Press `o` to move to the
  next sort column and uppercase `O` to reverse it without a mouse. The sort choice lasts for
  the current TUI session only; empty cells, such as process connection state, remain last.
- Keyboard navigation follows a drill-in model: select a resource with the arrow keys, press
  Enter to focus its active inspector view, and press Escape to return to the resource table.
  Press `n` or `i` to focus the navigator or inspector directly. Inspector tabs are labeled
  Overview (1), Telemetry (2), Commands (3), and Config (4); use `1`/`2`/`3`/`4` to select
  directly or `[`/`]` to move between them. Overview contains runtime and connection state;
  Telemetry contains only published device or process signals. Config shows structured driver
  or process launch settings with constructor secrets and environment values redacted.
- Lifecycle keys remain context-sensitive (`s` start, `x` stop, `r` restart, `c` connect,
  `d` disconnect, `v` recover). The selected target and valid actions are also shown above
  the inspector. The navigator has a separate connection column (`● connected`,
  `○ disconnected`, `◐ stale`, or `— offline`) so device connectivity is visible without
  opening the inspector. Uppercase `S`/`X` retain the bulk start/stop behavior for the selected
  kind. Uppercase `C` connects every eligible local device; already-connected, stopped,
  offline, and federated devices are skipped. Each action button displays its shortcut in
  parentheses, for example Start (s) and Disconnect (d). Those selected-resource shortcuts,
  along with tab/focus/navigation shortcuts already labeled in the TUI, are intentionally
  omitted from the Footer; the Footer retains bulk and less-visible global commands.
- Successful commands with a non-null return value open a scrollable result dialog with
  formatted JSON. Press Escape, Enter, `q`, or the Close button to dismiss it.
- Errors and the event log live in a collapsed Activity drawer. Its summary explicitly shows
  whether `a` opens or closes it; press `a` or click the summary bar to toggle the drawer.
  New alerts update the collapsed unread counters without opening the drawer or moving focus.
- Below 100 columns the TUI shows either the navigator or inspector. Select a resource to
  enter its inspector and press Escape to return to the navigator.
- TUI event-log memory is bounded by `tui.event_log_max_lines` (oldest retained lines are trimmed).
- `tui.event_log_default_hidden_topics` controls which topics start hidden from the TUI event log.
  Hidden topics are still ingested/processed by the TUI; they are simply not appended to the
  on-screen `RichLog` unless enabled from the Topics modal (`p`).
- Topic toggles in the Topics modal (`p`) control which incoming events enter the retained
  activity log. Closing the drawer suspends widget rendering, not event retention.
- Re-enabling a topic later resumes writing only for new incoming events (no historical backfill).
- Set `tui.event_log_default_hidden_topics: []` to start with all topics enabled, or `null` to use
  built-in defaults.
- `tui.event_log_manager_min_severity` filters `manager.log` lines written to the TUI event log.
- `tui.pub_queue_maxsize` bounds the TUI subscriber queue; when full, behavior is controlled by
  `tui.pub_queue_overflow_policy`:
  - `drop_newest`: reject incoming message
  - `drop_oldest`: evict one queued message and keep incoming message
- Press `l` in the TUI to clear both the retained and on-screen event-log buffers.
- High-rate telemetry and heartbeat messages are coalesced to the latest value before rendering;
  ordered logs, warnings, errors, lifecycle events, and command results are not coalesced.
- Startup timeouts (registration / process running / online) are logged as warnings; the stack continues.
- The `device_router` process is started automatically by the manager and is not listed under `processes:`.
- `external.rpc_port` is the **device_router** front door; `external.pub_port` is manager PUB.
- The manager binds its **internal** RPC on `internal_ports.rpc` and the router forwards to it.
- Router queue knobs (`router_*_queue_max`, `router_inflight_max`) control
  device-router overload behavior and memory ceilings under sustained load.
- `slow_pump_threshold_s` controls when the manager emits `manager.pump_slow`.
  Normal pumps only pay for clock reads and inexpensive counters; slow-pump
  events contain per-phase wall times, process/thread CPU deltas, work counts,
  queue depths, ZMQ readiness, and drain-cap hits. On platforms without
  `time.thread_time()`, `thread_cpu_s` is null and process CPU remains available.
- Telemetry/chunk cache knobs (`telemetry_cache_*`, `chunk_cache_*`) bound
  manager-side key growth for high-cardinality device/signal/stream workloads.
- `bind_host` controls external bind/listen host and can be wildcard (`0.0.0.0`, `*`, `[::]`).
- Local clients launched by `run_stack` (TUI + managed processes) always use loopback connect
  addresses (`tcp://127.0.0.1:<port>`) derived from the external ports.
- `manager.command_journal` is optional and disabled by default. When enabled, command
  execution records are written asynchronously to SQLite.
- Rotating JSONL logging is enabled by default for `run_stack`; omit `manager.logging` to
  use the values shown above, or set `manager.logging.enabled: false` to disable it.
- In TUI mode, the parent launcher forces child manager `MANAGER_LOG_STDERR=0` to avoid
  terminal rendering conflicts. Rotating JSONL logging remains active and is independent
  of the TUI and HDF writer.
- Manager sink writes:
  - `manager.log` events (filtered by `min_level`)
  - `manager.*_error` events (treated as `error` severity)
- Files are named `<instance_id>-<prefix>-<UTC-date>-<three-digit-shard>.jsonl` (for
  example, `vacuum-cryo-manager-2026-09-14-000.jsonl`). Each line is one JSON
  record containing the UTC timestamp, instance id, severity, topic, source, message,
  and the normalized event payload fields.
- `manager.logging.prefix` customizes the component after the instance id; the instance
  id is always included in the filename.
- Files rotate at each UTC day boundary and before a write would exceed `max_bytes`.
  Retention is enforced at startup and after every rotation by age and total size.
- Rapid duplicate stderr lines are de-duplicated in a short window to reduce terminal
  spam; JSONL records are not de-duplicated.
- Journal scope includes:
  - device commands (`type=command`)
  - process control commands (`manager.processes.start`, `manager.processes.stop`, `manager.processes.restart`)
  - process RPC envelope (`manager.processes.rpc`, for example `sequencer.start`, `hdf.rotate`)
- Command-journal action filter: `stream__*` and `telemetry__*` actions are skipped to
  avoid high-volume acquisition noise.
- Remote/public endpoint hints use `advertise_host` if set, otherwise:
  non-wildcard `bind_host`, otherwise first non-loopback host IP.
- Legacy keys are still accepted:
  `external_rpc_bind`, `external_pub_bind`, `registry_bind`, `internal_rpc_bind`,
  `process_hb_bind_base`, `process_data_bind_base`,
  `external_rpc_connect_local`, `external_pub_connect_local`.

## Device config (example)

```yaml
version: 1
device_id: dummy1

driver:
  module: experiment_control.drivers.dummy_driver
  class_name: DummyDriver
  # or:
  # file: src/experiment_control/drivers/dummy_driver.py

init_kwargs:
  port: 12345

device_metadata:
  device_type: hipace700
  location: rack_a

stream_metadata:
  trace:
    counts_to_volt: 3.05e-4
    adc_gain_db: 20.0

connect_check:
  enabled: true
  identity:
    model: "DummyFrequencyTrace"
    serial_number: "DUMMY-001"
  on_fail: disconnect   # disconnect | keep_connected

telemetry_calls: []     # empty list disables defaults
stream_calls: []        # empty list disables defaults

telemetry_period_s: 1.0
telemetry_after: []     # e.g. [set_frequency]; see below
heartbeat_period_s: 1.0
command_poll_period_s: 0.01
```

`telemetry_after` lists actions that bring the next telemetry read forward: it
runs 50 ms after the command, then the normal period continues from there. Use it
when a process waits for the readback of a setting. It avoids a short
`telemetry_period_s`, which would publish and record at the fast rate all the time.
The read covers all of the device's `telemetry_calls`, and a command that arrives
during it waits, so list only actions that need it. An unknown action name stops
the driver at start.

### Stream call schema (example)
```yaml
stream_calls:
  - method: traces
    outputs:
      - stream: trace
        dtype: float64
        shape: [3, 8192]
        units: V
        attrs:
          channel_names: ["error", "monitor", "control"]
          axis_names: ["channel", "sample"]
```

Notes:
- `shape` is required and describes a single shot.
- `connect_check` is optional and defaults to:
  - `enabled: false`
  - `identity: {}`
  - `on_fail: disconnect`
- When enabled, the manager runs a post-connect driver RPC `identity` check and compares
  configured `identity` fields using exact equality.
- `connect_check.identity` must be non-empty when `connect_check.enabled: true`.
- If the identity check fails:
  - manager reports `error_code: connect_check_failed`
  - default behavior is to disconnect immediately (`on_fail: disconnect`)
  - optional `on_fail: keep_connected` keeps the device connected but still reports failure
- Last connect-check result is exposed in `device.list_status` under `connect_check`.
- `outputs[].attrs` is stream-local metadata colocated with the stream call.
  `outputs[].units` and `outputs[].description` are also mirrored as stream attrs.
- `device_metadata` is device-level metadata (for example device type, location,
  and tags for sink processes such as Influx).
- `stream_metadata` is stream-level metadata (for example calibration factors,
  channel labels, and axis labels). These keys are written to HDF stream dataset
  attributes and override conflicting keys from `outputs[].attrs`.
- `run_meta_calls` is a per-measurement snapshot schema:
  - list of driver method calls + extractors used to build `run_metadata` dicts
  - snapshots are written by HDF writer under `/run_metadata/<device_id>/json`
  - snapshots are required at HDF measurement/file start for every enabled
    local or federated device that declares at least one call
  - calls run concurrently using the per-device `effective_rpc_timeout_ms`
    reported by `device.list_status`, plus a fixed transport allowance
  - start/rotation fails atomically if any declared snapshot is unavailable or
    invalid; failed rotation leaves the old file active
  - optional `manager.run_metadata` topic events are also ingested by HDF writer
    if another process publishes them.

### Settings of one PC (`local_overrides`)

`local_overrides: .state/scope.yaml` names an optional file, kept out of version
control, with this PC's choice for some settings of the device. It can only
change values the YAML already has, and streams' `shape` and `ring_slots`:

```yaml
init_kwargs: {sample_rate_hz: 1000000.0, samples_per_record: 40960}
streams: {waveforms: {shape: [6, 40960], ring_slots: 512}}
```

The path is relative to the working directory, like `driver.file`. The file is
read together with the YAML: at start, and on a driver restart with
`reload_config: true`. An invalid file is an error, not ignored. HDF files record
the config with the overrides applied. A stream's shared memory is about
`ring_slots` (default 1024) times the size of one frame.

Runtime override RPCs (manager-side, no YAML edit/restart):
- `device.metadata.get`
- `device.metadata.set` (`mode: merge|replace`)
- `device.metadata.clear` (`scope: all|device|stream`)

These publish updated `manager.device_config` immediately for local devices.

## Process config (example)

```yaml
version: 1
process_id: hdf_writer

process:
  module: experiment_control.processes.hdf_writer
  class_name: HdfWriter
  # or:
  # file: src/experiment_control/processes/hdf_writer.py

init_kwargs:
  out_dir: data
  filename: null
  timezone: America/Chicago
  rpc_timeout_ms: 2000
  rcvhwm: 10000
  write_every_s: 1.0
  buffer_max_messages: 200000
  flush_every_n: 200
  flush_every_s: 2.0
  context_resolve_ttl_s: 5.0          # max wait for matching context_id by seq
  context_pending_max_per_stream: 10000
  context_map_max_per_stream: 20000
  disabled_devices: []   # optional: device_ids to skip writing (default write-all)
  event_log_mode: all    # all | failures_only | none
  measurement_schema_path: examples/dummy_frequency_trace_sequencer/measurement.yaml  # optional

heartbeat_period_s: 1.0
heartbeat_timeout_s: 3.0
heartbeat_hard_timeout_s: 9.0  # optional; must be greater than heartbeat_timeout_s
shutdown_timeout_s: 3.0
restart_policy: NEVER
restart_backoff_s: 0.5
max_restarts: null
```

`restart_policy: ON_FAILURE` restarts a process that exits with an error, and one the manager
killed because its heartbeat stopped. A process stopped by an operator stays stopped.
`max_restarts` counts over the whole manager run.

Notes:
- `process.file` and `process.module` are mutually exclusive.
- The manager injects `process_id`, `manager_rpc` (router front door), `manager_pub`, and `heartbeat_endpoint` automatically.
- `heartbeat_period_s` is passed to the process runner if you supply it.
- `heartbeat_timeout_s` is the soft stale threshold. Staleness normally needs
  two rate-limited observations before failure. `heartbeat_hard_timeout_s` is
  an optional absolute ceiling; when omitted, the manager uses three times the
  soft timeout for backward compatibility.
- `disabled_devices` is the startup filter only; you can adjust it at runtime via
  HDF process RPC (`hdf.devices.get`, `hdf.devices.enable`, `hdf.devices.disable`,
  `hdf.rotate`).
- `event_log_mode` controls writes to `/events/data`:
  `all` writes all manager command/log rows, `failures_only` keeps failed commands
  plus warning/error/critical logs, and `none` disables event row writes.
- Stream context matching in HDF is seq-indexed and bounded:
  - `context_resolve_ttl_s`: unresolved samples are written with `context_id=-1`
    after this TTL.
  - `context_pending_max_per_stream`: cap for unresolved sample backlog per stream.
  - `context_map_max_per_stream`: cap for context descriptor map per stream.
  - This avoids stale context carry-forward and keeps memory bounded during long runs.
- `measurement_schema_path` enables schema-driven measurement metadata and notes:
  - `hdf.rotate` can take `measurement_profile` + `measurement_values`.
  - `hdf.measurement.schema.get` exposes schema to clients.
  - `hdf.measurement.note` appends rows to `/measurement/notes`.
  - Per-file metadata is written under `/measurement`:
    - attrs: `measurement_id`, `measurement_type`, `schema_version`, `started_wall_ns`,
      optional `ended_wall_ns`, optional `schema_source`
    - dataset `/measurement/header_json` (scalar UTF-8 string)
    - dataset `/measurement/notes` (append-only structured rows)
  - Device config/metadata snapshots are written under `/config/<device_id>`:
    - dataset `yaml` (raw device YAML text)
    - dataset `device_metadata_json` (effective device metadata JSON)
    - dataset `stream_metadata_json` (effective stream metadata JSON)
    - dataset `run_meta_calls_json` (configured run metadata schema JSON)
  - Per-measurement run snapshots are written under `/run_metadata/<device_id>/json`.
  - The new file is not published as active until all declared run snapshots
    have been collected and written.
  - Recommended startup policy: do not auto-start `hdf_writer`; start it when you
    are ready to open a new file via `hdf.rotate` with measurement parameters.
- Sequencer lifecycle and loaded YAML snapshots are written under `/sequencer`.
- For custom workflow-style managed processes, see `docs/state_machines.md`.

## Influx writer (wide mode)

`influx_writer` writes one Influx row per telemetry update (wide schema), not one row per signal.

Example `init_kwargs`:

```yaml
init_kwargs:
  instance_id: "lab_a"
  destinations:
    default:
      url: "http://127.0.0.1:8086"
      token: "${INFLUX_TOKEN}"
      org: "centrex"
      bucket: "telemetry"
      measurement: "unknown_device"   # fallback if type is unknown
  default_destination: "default"
  routes: {}
  include_device_type_tag: true
  include_quality_fields: true
  include_unit_fields: false
  device_type_key: "device_type"
  device_tag_keys: ["location"]
```

Behavior:
- Measurement name resolution:
  1. `routes.<device_id>.measurement`
  2. `routes.<device_id>.device_type`
  3. `device_metadata[device_type_key]` from `manager.device_config`
  4. destination fallback `measurement`
- Base tags: `instance_id`, `device_id`
- Optional tags:
  - `device_type` (when `include_device_type_tag=true`)
  - selected keys from `device_metadata` via `device_tag_keys` (for example `location`)
  - static destination tags and route tag overrides
- Fields:
  - one field per telemetry signal (`signal_name -> value`)
  - optional `signal_name__quality` string fields
  - optional `signal_name__unit` string fields
- Federated/remote devices are skipped (`source_kind=federated` / `is_remote=true`).

## Instance lifecycle recovery (lock + orphan cleanup)

`run_stack` now performs a startup preflight:

- probes manager RPC for a live manager on the same `instance_id`
- runs stale-child orphan cleanup before starting a new manager
- prints a startup lifecycle summary line:
  - `[run_stack] lifecycle: mode=<tui|headless> cleanup=<on|off> lock=<on|off> preflight=<run|skip>`

When you suspect a stuck/stale instance, use these tools in order:

1. Web UI: click the instance title in the header, then use `Dry-run` in `Orphan cleanup`.
2. Review `matched`/`candidates`, then use `Execute` to terminate stale child runners.
3. TUI fallback: `o` runs cleanup preview (dry-run), `O` executes cleanup after confirmation.

Lock status meanings shown in Web/TUI:

- `active`: lock is owned by the running manager process.
- `running_unlocked`: manager is reachable but no active lock is held.
- `stale`: lock file exists but its owner process is not alive.
- `missing`: no lock file exists for this instance.

Windows liveness probe note:

- On Windows, do not use `os.kill(pid, 0)` as a liveness probe.
- In this stack it can terminate the target process instead of acting as a pure probe.
- Use Win32 process-query APIs (`OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess`) for PID liveness checks.
- This applies to instance-lock status and orphan-cleanup stale-parent checks.

## Common issues

- **Heartbeat bind failed: Address in use**
  A previous process may still be running and holding the port. Find and stop it:

  ```powershell
  $ports = 5500,6000,6001,6200

  Get-NetTCPConnection -State Listen |
    Where-Object { $ports -contains $_.LocalPort } |
    Select-Object LocalAddress, LocalPort, OwningProcess
  ```

  If you already know the ports and want to force-kill the owning processes:

  ```powershell
  $ports = 6000,6101,6102,6103

  foreach ($port in $ports) {
      $conns = Get-NetTCPConnection -LocalPort $port -ErrorAction SilentlyContinue
      
      if ($conns) {
          $processIds = $conns | Select-Object -ExpandProperty OwningProcess | Sort-Object -Unique
          
          foreach ($procId in $processIds) {
              if ($procId -and $procId -ne 0) {
                  Write-Host "Killing PID $procId (port $port)"
                  Stop-Process -Id $procId -Force
              }
          }
      }
  }
  ```
