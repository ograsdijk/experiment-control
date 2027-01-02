"""Where a managed process keeps state across its own restarts."""

from __future__ import annotations

# Set by the manager for each process it starts. The file belongs to one manager
# run: a restarted process finds it, a restarted stack starts clean. Unset when a
# process runs on its own.
PROCESS_STATE_FILE_ENV = "EXPERIMENT_CONTROL_PROCESS_STATE_FILE"
