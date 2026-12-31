"""Settings of one PC on top of a device YAML (``local_overrides:``).

A device YAML may name a file that holds this PC's choice for some of its
settings, such as a digitizer's sample rate. The file lives outside version
control and is optional: without it the YAML applies unchanged. It can only
change values the YAML already has::

    init_kwargs: {sample_rate_hz: 1000000.0, samples_per_record: 40960}
    streams: {waveforms: {shape: [6, 40960], ring_slots: 512}}

Like ``driver.file``, the path is relative to the working directory. The file is
read whenever the YAML is, so at start and on a restart with ``reload_config``.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from ..utils.config_parsing import ConfigError, optional_dict, require_dict, require_str
from ..utils.yaml_helpers import load_yaml_file
from ..utils.yaml_round_trip import dump_yaml_preserving

_KEY = "local_overrides"
_SECTIONS = ("init_kwargs", "streams")
_STREAM_KEYS = ("shape", "ring_slots")


def apply_local_overrides(
    raw: dict[str, Any], yaml_text: str
) -> tuple[dict[str, Any], str]:
    """The effective device config and its YAML text (what HDF files record)."""
    if raw.get(_KEY) is None:
        return raw, yaml_text
    path = Path(require_str(raw[_KEY], path=[_KEY])).expanduser().resolve()
    if not path.is_file():
        return raw, yaml_text
    try:
        overrides = require_dict(load_yaml_file(path) or {}, path=[])
        if unknown := sorted(str(key) for key in overrides if key not in _SECTIONS):
            raise ConfigError("<root>", f"unknown keys {unknown}")
        merged = copy.deepcopy(raw)
        _override_init_kwargs(merged, overrides)
        _override_streams(merged, overrides)
    except (ConfigError, ValueError) as exc:
        raise ConfigError(_KEY, f"{path}: {exc}") from None
    return merged, dump_yaml_preserving(merged, yaml_text)


def _override_init_kwargs(merged: dict[str, Any], overrides: dict[str, Any]) -> None:
    values = optional_dict(overrides.get("init_kwargs"), path=["init_kwargs"])
    init_kwargs = optional_dict(merged.get("init_kwargs"), path=["init_kwargs"])
    for name, value in values.items():
        if name not in init_kwargs:
            raise ConfigError(f"init_kwargs.{name}", "is not set in the device YAML")
        init_kwargs[name] = value


def _override_streams(merged: dict[str, Any], overrides: dict[str, Any]) -> None:
    streams = optional_dict(overrides.get("streams"), path=["streams"])
    outputs = {
        output.get("stream"): output
        for call in merged.get("stream_calls") or []
        for output in call.get("outputs") or []
    }
    for stream, raw_values in streams.items():
        where = f"streams.{stream}"
        if stream not in outputs:
            raise ConfigError(where, "is not a stream of the device YAML")
        values = require_dict(raw_values, path=["streams", stream])
        if unknown := sorted(str(key) for key in values if key not in _STREAM_KEYS):
            raise ConfigError(where, f"unknown keys {unknown}")
        if "shape" in values:
            _check_shape(values["shape"], outputs[stream].get("shape"), where)
        if "ring_slots" in values and not _is_count(values["ring_slots"]):
            raise ConfigError(f"{where}.ring_slots", "must be a positive integer")
        outputs[stream].update(values)


def _is_count(value: Any) -> bool:
    return type(value) is int and value > 0


def _check_shape(shape: Any, declared: Any, where: str) -> None:
    if not isinstance(shape, list) or not all(_is_count(n) for n in shape):
        raise ConfigError(f"{where}.shape", "must be a list of positive integers")
    if len(shape) != len(declared or []):
        raise ConfigError(f"{where}.shape", "must keep the number of dimensions")
