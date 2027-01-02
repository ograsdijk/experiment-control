# Watchdog Process

The watchdog is a managed process that evaluates telemetry-driven alarm rules and triggers actions (usually safe shutdown commands) when alarms become true. It runs asynchronously, independent of command traffic.

## How it fits in

1. The watchdog starts, loads one or more YAML rulesets, and subscribes to `manager.telemetry_update`.
2. On each tick, it evaluates alarm conditions against cached telemetry.
3. When a rule triggers, it publishes watchdog events and sends command actions via the manager.

## YAML schema (v1)

Each YAML file is a ruleset (`watchdog_id`).

```yaml
version: 1
watchdog_id: vacuum_watchdog
enabled: true   # optional, default true -- load-time starting state for this
                # ruleset; watchdog.enable/disable/enable_all/disable_all
                # still control it at runtime after the process is up. Set
                # false for a ruleset that should start disabled until a
                # sequence or operator explicitly enables it.

defaults:
  max_age_s: 2.0
  stable_for_s: 0.0
  cooldown_s: 5.0
  latch: false
  on_unknown: ignore   # ignore | trigger

rules:
  - name: vacuum_high_hv_off
    severity: critical
    message: "Vacuum high: turning off HV"

    inputs:
      telemetry:
        - as: vac_p
          device: vgc301
          signal: pressure
          max_age_s: 2.0     # optional override

    condition:
      gt: ["${vac_p.value}", 1.0e-6]   # ALARM WHEN TRUE

    stable_for_s: 2.0      # optional override
    cooldown_s: 10.0       # optional override
    latch: true            # optional override
    on_unknown: trigger    # optional override

    actions:
      - command:
          device_id: hv
          action: enable_output
          params: {enabled: false}
          timeout_s: 2.0     # optional
          retries: 1         # optional (1 = one extra retry)

      - command:
          device_id: hv
          action: set_voltage
          params: {voltage: 0.0}
```

Notes:
- `defaults.*` apply to every rule unless overridden.
- `max_age_s` defaults to `defaults.max_age_s` per telemetry binding.
- `severity` must be one of `info`, `warn`, `critical` (load-time enforced).
- `inputs.telemetry` is required for now.

## Telemetry binding environment

For `as: vac_p`, the rule environment provides:

- `vac_p.value`
- `vac_p.age_s`
- `vac_p.quality`
- `vac_p.device`
- `vac_p.signal`
- `vac_p.ok`

Bindings are available to template expressions inside `${...}`.

For a valid binding, `ok` is `true` and `value` contains the sample value. An
optional binding (`required: false`) remains available when its sample is
missing, stale, or not `OK`; in that case `ok` is `false` and `value` is
`null`. Guard optional values before comparing them:

```yaml
condition:
  and:
    - eq: ["${vac_p.ok}", true]
    - gt: ["${vac_p.value}", 1.0e-6]
```

## Unknown telemetry handling

A binding is **usable** only if:
- sample exists
- `quality == "OK"`
- `age_s <= max_age_s`

If any required binding is unusable, the rule is **UNKNOWN**.
- `on_unknown: ignore` ? alarm = false (stable timer resets)
- `on_unknown: trigger` ? alarm = true (still subject to stability/cooldown)

`on_unknown: trigger` is fail-safe and bypasses valid-sample confirmation,
because unavailable telemetry cannot supply confirmable samples.

An unusable optional binding does not make the rule unknown. Its alias has
`ok: false`, allowing other optional inputs in the same rule to continue
evaluating independently.

## Rule evaluation semantics

- `condition` is an **alarm**: if it evaluates `true`, the rule wants to trigger.
- `stable_for_s` requires the alarm to stay true for a duration before triggering.

### Distinct-sample confirmation

Rules may require consecutive, newly received manager telemetry samples before
they act. This prevents repeated watchdog ticks over one cached spike from
counting as separate readings:

```yaml
confirmation:
  sample_alias: pressure
  consecutive_samples: 3
```

The selected telemetry input must be fresh and `quality: OK`; a new low,
BAD, missing, stale, or false-condition sample resets its streak. The manager's
`t_mono_recv` identifies a new sample. `stable_for_s`, arming, latching, and
cooldown still apply in addition to confirmation. Status and trigger events
include configured confirmation and its bounded accepted-sample evidence.

For one shared action chain that can be confirmed by any independent source,
use branch conditions. Each branch keeps its own streak, so readings from
different gauges never combine and an unavailable gauge does not block another:

```yaml
confirmation:
  consecutive_samples: 3
  any:
    - sample_alias: p_rc
      condition: {gt: ["${p_rc.value}", 1.0e-2]}
    - sample_alias: p_eql
      condition: {gt: ["${p_eql.value}", 1.0e-2]}
```
- `cooldown_s` prevents retriggering too quickly.
- `latch: true` triggers once until a manual clear.

Stable timer logic:
- starts on the first `true` alarm
- keeps counting while alarm remains true
- resets when alarm becomes false

## Actions

Each action is **exactly one** of two types — `command` (device RPC) or
`process` (process RPC). Mixing both keys in one action, or neither, is a
config error.

```yaml
actions:
  - command:                 # device RPC
      device_id: hv
      action: enable_output
      params: {enabled: false}
  - process:                 # process RPC (e.g. pause the sequencer)
      process_id: sequencer
      action: sequencer.pause
      params: {}
```

A `command` action sends a device command via the manager:

```json
{
  "type": "command",
  "device_id": "hv",
  "action": "enable_output",
  "params": {"enabled": false},
  "caller_process_id": "watchdog"
}
```

A `process` action wraps the verb in the manager's process-RPC envelope:

```json
{
  "type": "manager.processes.rpc",
  "process_id": "sequencer",
  "request": {"type": "sequencer.pause", "params": {}},
  "caller_process_id": "watchdog"
}
```

For `sequencer.pause` and `sequencer.stop` the watchdog adds the trip
context to the params, so the sequencer can show who paused it and why:
`reason` (the rule's `message`, or "watchdog rule 'name' tripped"),
`source: watchdog`, and `trigger` (`watchdog_id`, `rule`, `severity`,
`trip_id`, the same id as the `manager.watchdog.action_*` events). Values set
in the rule's `params` take precedence, e.g. a pause-specific `reason`. Other
process actions get their `params` unchanged.

A failed attempt that still has retries remaining is published as
`manager.watchdog.action_retry`. Only an exhausted action is published as
`manager.watchdog.action_failed`; it does **not** block the remaining actions in
the rule. Successful attempts and the final chain summary are also published.

Retries:
- `retries: 0` = one attempt
- `retries: 1` = two attempts

### Implementation note (cleanup debt)

The `manager.processes.rpc` envelope above is hand-built in three places —
`WatchdogProcess._execute_actions`, `client/apis/_base` (the SDK facade), and
`fastapi/app.py` (the gateway) — and `StateMachineProcessBase.command()`
similarly hand-builds the `command` envelope. If the envelope shape changes,
all of these must be updated in lockstep. A shared builder (on
`ManagedProcessBase` or a small helper) would centralize it. Deferred:
low-risk while the shapes are stable, and the right fix spans the SDK + gateway
beyond the watchdog.

## Watchdog RPC (via `manager.processes.rpc`)

Use the manager `manager.processes.rpc` API to call watchdog RPCs.

### `watchdog.status`
Returns loaded rules and state, including the latest evaluated alarm state when
the watchdog has completed at least one rule tick.

```json
{"type": "watchdog.status"}
```

### `watchdog.clear_latch`
Clear latch for a specific rule, or all rules.

```json
{"type": "watchdog.clear_latch", "params": {"watchdog_id": "vacuum_watchdog", "rule": "vacuum_high_hv_off"}}
```

```json
{"type": "watchdog.clear_latch", "params": {"all": true}}
```

If `watchdog_id` is omitted and the rule name is ambiguous, the watchdog returns an error listing matches.

### `watchdog.enable` / `watchdog.disable`
Enable or disable a specific watchdog ruleset.

```json
{"type": "watchdog.enable", "params": {"watchdog_id": "vacuum_watchdog"}}
```

```json
{"type": "watchdog.disable", "params": {"watchdog_id": "vacuum_watchdog"}}
```

### `watchdog.enable_all` / `watchdog.disable_all`

```json
{"type": "watchdog.enable_all"}
```

```json
{"type": "watchdog.disable_all"}
```

## Sequence-scoped gating (`requires.watchdog_ids`)

A sequence that depends on a ruleset that starts disabled (`enabled: false`
in its YAML — e.g. a per-laser lock watchdog that must not trip for lasers
the current sequence isn't using) can declare it in the top-level `requires:`
block:

```yaml
requires:
  watchdog_ids: [linien_rotational-cooling_lock_watchdog]
steps:
  - call: {device: synthhd_cavity1_1, action: set_frequency, params: {...}}
```

The sequence parser (`experiment_control.sequencer.ast.parse_sequence`)
rewrites the sequence body into `watchdog.enable` for each id, the original
steps, then `watchdog.disable` for each id in a synthetic `try/finally` —
the same guaranteed-cleanup path (`SequencerRuntime._begin_terminal_unwind`)
that a hand-written `try:`/`finally:` block relies on, so the watchdog is
disabled on success, on error, and on abort/cancel alike. `disable` is
idempotent for an id that was never actually enabled (e.g. because an
earlier id's enable call failed), so declaring several ids is safe even if
enabling one of them errors mid-sequence.

This replaces hand-writing the enable/disable calls and the wrapping
`try:`/`finally:` in every sequence that needs it — write the ids once in
`requires.watchdog_ids`, not as steps. `watchdog_ids` must be a non-empty
list of non-empty strings; declare every ruleset the sequence needs,
including one for hardware it depends on but never calls directly (e.g. a
laser whose lock must hold for the physics even though the sequence doesn't
address that laser's driver).

`meta.watchdog_ids` is no longer supported (`meta` is documentation only —
`name`/`description` — never read by the engine); a sequence that still
declares it there fails to parse with a `TypeError` pointing at
`requires.watchdog_ids`. See `docs/sequencer_config.md` for the rest of the
`requires:` schema, including `requires.hdf_writing`.

Caveat: because this rewrite happens at parse time, the TUI/UI's per-step
source-line highlighting (`sequencer.source_info`) won't resolve source
lines for a sequence's real steps when `watchdog_ids` is set, since their
position in the parsed tree no longer matches their position in the raw
YAML `steps:` list. Execution and cleanup semantics are unaffected.

## Events (published by manager)

The watchdog publishes events through the manager event bus:

- `manager.watchdog.rules_loaded`
- `manager.watchdog.triggered`
- `manager.watchdog.latched`
- `manager.watchdog.action_started`
- `manager.watchdog.action_retry`
- `manager.watchdog.action_succeeded`
- `manager.watchdog.action_failed`
- `manager.watchdog.action_chain_completed`
- `manager.watchdog.action_chain_error`
- `manager.watchdog.recovered`
- `manager.watchdog.latch_cleared`
- `manager.watchdog.rule_error`

Every new lifecycle event for one remediation run carries the same `trip_id`.
`recovered` means the monitored condition returned positively known-safe; for
a latching rule the latch may remain set until a separate `latch_cleared` event.

The former `manager.watchdog.action_sent` and `manager.watchdog.cleared` topics
remain available as deprecated compatibility aliases. They are not duplicated
in the manager's persisted logs.

See `protocol.md` for payload fields.

## State across a restart

A restarted watchdog process keeps which rulesets are enabled, which rules are armed and
which are latched, and publishes `manager.watchdog.state_restored`. A changed `enabled:`
default in the rules file wins over the kept state. Cooldowns, `stable_for_s` timers and
sample confirmations start again. The state belongs to one manager run: restarting the
stack starts from the rules files.

## CLI

Example:

```bash
python -m experiment_control.processes.watchdog \
  --id watchdog_main \
  --rules monitors/vacuum.yaml \
  --rules monitors/temp.yaml \
  --tick-s 0.5
```
