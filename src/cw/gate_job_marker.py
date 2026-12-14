"""Read-only view of a worktree's live gate jobs (#4267).

``.claude/scripts/gate_job.py`` runs a quality gate or a push as a detached
job and keeps its state under ``<worktree>/.cw/gate-jobs/<id>/``: ``job.json``
(written after the runner's ``lock`` is taken), ``lock`` (held by the runner for
the job's whole life) and ``exit.json`` (written when the gate returns). A job
is live while its lock is held and it has no ``exit.json``.

The Stop hook and ``cw result emit`` read this so a headless worker cannot end
its turn, or emit, while a gate job it started is still running. The scripts
directory cannot import ``cw``, so the layout is duplicated here and pinned by
``tests/test_gate_job_cw_hooks.py`` against a job the real script launched.

A leaf module: it imports only ``cw._flock``. Every read fails open: a missing
directory, unreadable or corrupt ``job.json`` or an unopenable lock means "not
live", because a stuck turn is worse than a missed wait.
"""

from __future__ import annotations

import fcntl
import json
import re
from typing import TYPE_CHECKING, NamedTuple

from cw._flock import try_flock_until

if TYPE_CHECKING:
    from pathlib import Path

GATE_JOBS_DIRNAME = ".cw/gate-jobs"
_JOB_FILE = "job.json"
_LOCK_FILE = "lock"
_EXIT_FILE = "exit.json"
_JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
# One non-blocking probe: never wait on a job's lock.
_PROBE_TIMEOUT_S = 0.0
_PROBE_POLL_S = 0.0


class LiveGateJob(NamedTuple):
    """A running gate job: its id, gate name and the runner script path."""

    job_id: str
    name: str
    script: str
    started: float


def _read_job(directory: Path) -> LiveGateJob | None:
    try:
        data = json.loads((directory / _JOB_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    script = data.get("script")
    started = data.get("started")
    if not isinstance(name, str) or not isinstance(script, str):
        return None
    if isinstance(started, bool) or not isinstance(started, int | float):
        return None
    return LiveGateJob(directory.name, name, script, float(started))


def _lock_held(directory: Path) -> bool:
    """Whether another open file description holds the job's lock."""
    try:
        with (directory / _LOCK_FILE).open(encoding="utf-8") as handle:
            acquired = try_flock_until(
                handle, timeout_s=_PROBE_TIMEOUT_S, poll_interval_s=_PROBE_POLL_S
            )
            if acquired:
                fcntl.flock(handle, fcntl.LOCK_UN)
            return not acquired
    except OSError:
        return False


def _is_live(directory: Path) -> bool:
    if (directory / _EXIT_FILE).exists():
        return False
    return _lock_held(directory) and not (directory / _EXIT_FILE).exists()


def live_gate_jobs(worktree: Path) -> list[LiveGateJob]:
    """The live gate jobs under *worktree*, oldest first."""
    state = worktree / GATE_JOBS_DIRNAME
    try:
        directories = [
            entry
            for entry in state.iterdir()
            if entry.is_dir() and _JOB_ID_RE.fullmatch(entry.name)
        ]
    except OSError:
        return []
    live: list[LiveGateJob] = []
    for directory in directories:
        job = _read_job(directory)
        if job is not None and _is_live(directory):
            live.append(job)
    return sorted(live, key=lambda job: job.started)
