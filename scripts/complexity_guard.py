"""C901 complexity guard over all of ``src`` with a baseline of existing offenders.

ruff's C901 limit (10) applies to every function in ``src``. Functions that were
already over it when the guard was widened are listed in
``scripts/complexity_baseline.json`` with their complexity then, and may not get
more complex. So:

- a function not in the baseline fails above 10;
- a baselined function fails above its recorded complexity;
- a baselined function that got simpler, or no longer exists, passes, with a
  note to lower the baseline (``--update``) so it cannot grow back.

Entries are keyed by file and function name, not line, so unrelated edits do
not break the check. Two functions with the same name in one file are paired
largest to largest.

Usage (from the repo root; ``ci_check.py`` runs the check):

    uv run python scripts/complexity_guard.py            # check
    uv run python scripts/complexity_guard.py --update   # rewrite the baseline

Only run ``--update`` to lower entries or after a deliberate decision to accept
a more complex function; review the diff of the baseline like code.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "complexity_baseline.json"
TARGET = "src"
_MESSAGE = re.compile(r"^`(?P<name>.+?)` is too complex \((?P<value>\d+) > (?P<limit>\d+)\)$")

Offenders = dict[str, dict[str, list[int]]]


def measure() -> tuple[Offenders, int]:
    """Return {file: {function: [complexity, ...]}} for C901 offenders, and the limit."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            TARGET,
            "--select",
            "C901",
            "--output-format",
            "json",
            "--exit-zero",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"ruff failed with exit code {proc.returncode}")
    found: Offenders = defaultdict(lambda: defaultdict(list))
    limit = 10
    for item in json.loads(proc.stdout or "[]"):
        match = _MESSAGE.match(str(item.get("message", "")))
        if item.get("code") != "C901" or match is None:
            raise SystemExit(f"unexpected ruff output: {item!r}")
        path = Path(item["filename"]).resolve().relative_to(ROOT).as_posix()
        found[path][match["name"]].append(int(match["value"]))
        limit = int(match["limit"])
    result = {
        path: {name: sorted(values, reverse=True) for name, values in sorted(funcs.items())}
        for path, funcs in sorted(found.items())
    }
    return result, limit


def load_baseline() -> Offenders:
    if not BASELINE.exists():
        return {}
    data = json.loads(BASELINE.read_text(encoding="utf-8"))
    return {
        path: {name: sorted(values, reverse=True) for name, values in funcs.items()}
        for path, funcs in data.get("functions", {}).items()
    }


def write_baseline(current: Offenders, limit: int) -> None:
    payload = {
        "comment": (
            "C901 offenders allowed by scripts/complexity_guard.py, at their "
            f"complexity when recorded (limit {limit}). Lower entries as functions "
            "get simpler; never raise one to make a change pass."
        ),
        "functions": current,
    }
    text = json.dumps(payload, indent=2)
    # One line per function, so baseline diffs read like the change they record.
    text = re.sub(
        r"\[\s*(\d+(?:,\s*\d+)*)\s*\]",
        lambda m: "[" + ", ".join(re.split(r",\s*", m.group(1))) + "]",
        text,
    )
    BASELINE.write_text(text + "\n", encoding="utf-8")


def compare(current: Offenders, baseline: Offenders, limit: int) -> tuple[list[str], list[str]]:
    """Return (failures, notes)."""
    failures: list[str] = []
    notes: list[str] = []
    for path, funcs in current.items():
        for name, values in funcs.items():
            allowed = baseline.get(path, {}).get(name, [])
            for index, value in enumerate(values):
                if index >= len(allowed):
                    failures.append(f"{path}: `{name}` is too complex ({value} > {limit})")
                elif value > allowed[index]:
                    failures.append(
                        f"{path}: `{name}` grew from {allowed[index]} to {value} "
                        f"(baseline; limit for new code is {limit})"
                    )
                elif value < allowed[index]:
                    notes.append(f"{path}: `{name}` dropped from {allowed[index]} to {value}")
            for value in allowed[len(values):]:
                notes.append(f"{path}: `{name}` ({value}) is no longer over {limit}")
    for path, funcs in baseline.items():
        for name, allowed in funcs.items():
            if name not in current.get(path, {}):
                for value in allowed:
                    notes.append(f"{path}: `{name}` ({value}) is no longer over {limit} or gone")
    return failures, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update", action="store_true", help="rewrite the baseline from the current code")
    args = parser.parse_args(argv)

    current, limit = measure()
    if args.update:
        write_baseline(current, limit)
        count = sum(len(v) for funcs in current.values() for v in funcs.values())
        print(f"Baseline written: {count} functions over {limit} in {len(current)} files.")
        return 0

    failures, notes = compare(current, load_baseline(), limit)
    for note in notes:
        print(f"note: {note}")
    if notes:
        print(
            "note: lower the baseline with `uv run python scripts/complexity_guard.py --update` "
            "so these cannot grow back."
        )
    if failures:
        for failure in failures:
            print(f"error: {failure}")
        print(
            f"{len(failures)} complexity failure(s). Split the function, or see "
            "scripts/complexity_guard.py for when the baseline may change."
        )
        return 1
    count = sum(len(v) for funcs in current.values() for v in funcs.values())
    print(f"Complexity guard passed ({count} baselined functions over {limit}, none grew).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
