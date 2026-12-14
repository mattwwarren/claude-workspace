"""Detached conflict-repair jobs: slot state, launcher and harvest (#4269).

The repair recipes' post-lock work (fetch, merge or rebase, the operator's
repair and verify commands, the freeze gate, push and arm) used to run inside
the dispatch tick, bounded by per-command deadlines. It now runs, unchanged,
in a detached child (:mod:`~cw.reconcile.review_recipes.repair_job_worker`)
with no deadline. The tick only launches it and, on a later tick, harvests it.

One slot per repository, ``state_dir()/repair-jobs/<slot>/``:

- ``lock`` — taken by the launcher and inherited by the child: held means the
  job is alive.
- ``request.json`` — written by the launcher: present means the slot is busy.
- ``worker.json`` / ``command.json`` / ``push.json`` / ``result.json`` —
  written by the child: its pid, the running command's group, the shas just
  before the disarm and push, and ``saturate``.
- ``slow_signalled`` — written by the tick once the slow (or orphaned) signal
  went out.
- ``job.log`` / ``command.log`` — the child's log and the live command output.

Harvest runs under ``sessions_lock`` and does file I/O, ``psutil`` reads and
event writes only, no subprocess (ADR-0019). Retiring a slot unlinks
``request.json``; nothing here removes a directory tree.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final

import psutil
from pydantic import BaseModel, ConfigDict

from cw._flock import try_flock_until
from cw.atomic import atomic_write_text
from cw.config import state_dir
from cw.events import record_event
from cw.exceptions import CwError
from cw.executor_launch import _launch_logged_subprocess
from cw.models import OrchestratorEventType
from cw.reconcile._shared import _PAUSED_STATUS_KEY
from cw.reconcile.deferred import PostLockJob
from cw.reconcile.review_recipes._shared import (
    _EVIDENCE_EXPECTED_SHA,
    _EVIDENCE_NEW_SHA,
    _PAYLOAD_KEY_CLIENT,
    _PAYLOAD_KEY_DISPOSITION,
    _PAYLOAD_KEY_EVIDENCE_SNAPSHOT,
    _PAYLOAD_KEY_LANE,
    _PAYLOAD_KEY_RECIPE,
    _PAYLOAD_KEY_SESSION_ID,
    _PAYLOAD_KEY_TICKET_ID,
    _emit_pr_action_failed,
)
from cw.reconcile.review_recipes.repair_git import _remove_scratch, scratch_path_for
from cw.repair_disposition import RepairDisposition
from cw.worktree import _git_dir, resolve_worktree_base

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Mapping

    from cw.models import ClientConfig
    from cw.reconcile.review_recipes.repair_engine import AttemptLatch, RepairJob

_logger = logging.getLogger("cw.reconcile.review_recipes")

JOBS_DIRNAME: Final = "repair-jobs"
LOCK_FILE: Final = "lock"
REQUEST_FILE: Final = "request.json"
WORKER_FILE: Final = "worker.json"
COMMAND_FILE: Final = "command.json"
PUSH_FILE: Final = "push.json"
RESULT_FILE: Final = "result.json"
SLOW_MARKER: Final = "slow_signalled"
JOB_LOG: Final = "job.log"
COMMAND_LOG: Final = "command.log"
# Everything a new launch clears; the two logs are truncated by their writers.
_STALE_FILES: Final = (WORKER_FILE, COMMAND_FILE, PUSH_FILE, RESULT_FILE, SLOW_MARKER)

SLOW_ATTENTION_REASON: Final = "repair_job_slow"
_MARK_SLOW: Final = "slow"
_MARK_ORPHANED: Final = "orphaned"
_SLOT_HASH_CHARS: Final = 8
WORKER_MODULE: Final = "cw.reconcile.review_recipes.repair_job_worker"

# Running worker handles, polled at each harvest so a long-lived dispatch loop
# accumulates no zombies.
_CHILDREN: list[subprocess.Popen[bytes]] = []


class RepairJobRequest(BaseModel):
    """What the launcher hands the detached job (``request.json``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    recipe: str
    client: str
    ticket_id: str
    pr_url: str
    branch: str
    base_branch: str
    session_id: str | None
    repo: Path
    scratch: Path
    label: str
    payload_base: dict[str, object]
    started_at: datetime
    slow_after_seconds: int

    @property
    def latch_key(self) -> tuple[str, str, str]:
        return self.client, self.ticket_id, self.pr_url


class PushRecord(BaseModel):
    """``push.json``: written just before the disarm and the push."""

    model_config = ConfigDict(extra="forbid")

    expected_sha: str
    new_sha: str


class CommandRecord(BaseModel):
    """``command.json``: the running declared command's process group."""

    model_config = ConfigDict(extra="forbid")

    pgid: int
    started: float
    argv0: str


class JobResult(BaseModel):
    """``result.json``: whether the tick saturates the recipe's latch."""

    model_config = ConfigDict(extra="forbid")

    saturate: bool


class WorkerRecord(BaseModel):
    """``worker.json``: the detached job's pid."""

    model_config = ConfigDict(extra="forbid")

    pid: int


# --- slots -------------------------------------------------------------------


def jobs_root() -> Path:
    return state_dir() / JOBS_DIRNAME


def slot_key(client_cfg: ClientConfig) -> str:
    """``<git dir name>-<8 hex of its resolved path>``: one slot per repository."""
    git_dir = _git_dir(client_cfg).resolve()
    digest = hashlib.sha256(str(git_dir).encode("utf-8")).hexdigest()
    return f"{git_dir.name}-{digest[:_SLOT_HASH_CHARS]}"


def slot_dir(key: str) -> Path:
    return jobs_root() / key


def slot_occupied(client_cfg: ClientConfig) -> bool:
    """A job for this repository is running or awaiting harvest."""
    return (slot_dir(slot_key(client_cfg)) / REQUEST_FILE).exists()


def read_request(slot: Path) -> RepairJobRequest:
    """``request.json``; raises ``OSError`` or ``ValidationError``."""
    text = (slot / REQUEST_FILE).read_text(encoding="utf-8")
    return RepairJobRequest.model_validate_json(text)


def read_push(slot: Path) -> PushRecord | None:
    """``push.json`` when present; raises on a corrupt one."""
    path = slot / PUSH_FILE
    if not path.exists():
        return None
    return PushRecord.model_validate_json(path.read_text(encoding="utf-8"))


def _read_worker_pid(slot: Path) -> int | None:
    path = slot / WORKER_FILE
    if not path.exists():
        return None
    return WorkerRecord.model_validate_json(path.read_text(encoding="utf-8")).pid


def write_worker(slot: Path, pid: int) -> None:
    atomic_write_text(slot / WORKER_FILE, WorkerRecord(pid=pid).model_dump_json())


def write_command(slot: Path, pgid: int, argv0: str) -> None:
    """Record the running command's group; its start time guards pid reuse."""
    started = psutil.Process(pgid).create_time()
    record = CommandRecord(pgid=pgid, started=started, argv0=argv0)
    atomic_write_text(slot / COMMAND_FILE, record.model_dump_json())


def write_push(slot: Path, expected_sha: str, new_sha: str) -> None:
    record = PushRecord(expected_sha=expected_sha, new_sha=new_sha)
    atomic_write_text(slot / PUSH_FILE, record.model_dump_json())


def write_result(slot: Path, *, saturate: bool) -> None:
    atomic_write_text(
        slot / RESULT_FILE, JobResult(saturate=saturate).model_dump_json()
    )


def _lock_held_elsewhere(slot: Path) -> bool:
    """True when another open file description holds the slot lock."""
    with (slot / LOCK_FILE).open("a+", encoding="utf-8") as handle:
        return not try_flock_until(handle, timeout_s=0, poll_interval_s=0)


# --- failure emission ----------------------------------------------------------


def _failure_error(
    slot: Path, request: RepairJobRequest, push: PushRecord | None, cause: str
) -> str:
    log = slot / JOB_LOG
    if push is None:
        return (
            f"{cause}; the job had not reached the push step, so nothing was"
            f" disarmed or pushed. Log: {log}"
        )
    return (
        f"{cause}; the push may have landed: compare origin/{request.branch} with"
        f" expected_sha {push.expected_sha} (repaired head {push.new_sha})."
        f" Auto-merge may have been disarmed and is NOT re-armed by cw; check"
        f" {request.pr_url}. Log: {log}"
    )


def emit_job_failure(
    slot: Path,
    request: RepairJobRequest,
    disposition: RepairDisposition,
    *,
    cause: str,
) -> None:
    """The one ``pr.action_failed`` for a job that ended without its own park.

    Shared by harvest (a lost job) and the job's own signal handler (cancel,
    interrupt). With ``push.json`` present its two shas join the evidence.
    """
    push = read_push(slot)
    payload = dict(request.payload_base)
    base = payload.get(_PAYLOAD_KEY_EVIDENCE_SNAPSHOT)
    evidence: dict[str, object] = dict(base) if isinstance(base, dict) else {}
    if push is not None:
        evidence[_EVIDENCE_EXPECTED_SHA] = push.expected_sha
        evidence[_EVIDENCE_NEW_SHA] = push.new_sha
    payload[_PAYLOAD_KEY_EVIDENCE_SNAPSHOT] = evidence
    payload[_PAYLOAD_KEY_DISPOSITION] = disposition.value
    _emit_pr_action_failed(
        payload,
        error=_failure_error(slot, request, push, cause),
        ticket_id=request.ticket_id,
    )


# --- launch --------------------------------------------------------------------


def _request_for(job: RepairJob) -> RepairJobRequest:
    spec = job.spec
    return RepairJobRequest(
        recipe=spec.recipe,
        client=job.client,
        ticket_id=job.ticket_id,
        pr_url=job.pr_url,
        branch=job.branch,
        base_branch=job.base_branch,
        session_id=job.session_id,
        repo=_git_dir(job.client_cfg),
        scratch=scratch_path_for(
            resolve_worktree_base(job.client_cfg), job.ticket_id, spec.scratch_prefix
        ),
        label=spec.label,
        payload_base=job.payload_base,
        started_at=datetime.now(UTC),
        slow_after_seconds=spec.slow_after_seconds(job.client_cfg),
    )


def spawn_repair_worker(slot: Path, lock_fd: int) -> int:
    """Start the detached job for *slot*, handing it the held *lock_fd*.

    Returns the child's pid. ``-P`` keeps a ``cw`` package in the working
    directory off ``sys.path``. Raises ``OSError`` when it cannot launch.
    """
    argv = [sys.executable, "-P", "-m", WORKER_MODULE, str(slot), str(lock_fd)]
    proc = _launch_logged_subprocess(
        slot, argv, dict(os.environ), Path(JOB_LOG), pass_fds=(lock_fd,)
    )
    _CHILDREN.append(proc)
    return proc.pid


def launch_repair_job(job: RepairJob) -> str | None:
    """Post-lock: start *job* detached; its ticket id, or None when skipped.

    Skipped when the repository's slot lock is held or its request is still
    unharvested (the act phase already skips an occupied slot; this closes the
    window between act and launch). On a launch ``OSError`` the request is
    removed and the error re-raised for ``_run_isolated`` to record.
    """
    slot = slot_dir(slot_key(job.client_cfg))
    slot.mkdir(parents=True, exist_ok=True)
    request_path = slot / REQUEST_FILE
    with (slot / LOCK_FILE).open("a+", encoding="utf-8") as handle:
        locked = try_flock_until(handle, timeout_s=0, poll_interval_s=0)
        if not locked or request_path.exists():
            _logger.info(
                "repair_job_slot_busy slot=%s ticket=%s", slot.name, job.ticket_id
            )
            return None
        for name in _STALE_FILES:
            (slot / name).unlink(missing_ok=True)
        atomic_write_text(request_path, _request_for(job).model_dump_json())
        try:
            pid = spawn_repair_worker(slot, handle.fileno())
        except OSError:
            request_path.unlink(missing_ok=True)
            raise
    _logger.info(
        "repair_job_launched client=%s ticket=%s recipe=%s pid=%s log=%s",
        job.client,
        job.ticket_id,
        job.spec.recipe,
        pid,
        slot / JOB_LOG,
    )
    return job.ticket_id


# --- harvest -------------------------------------------------------------------


def _poll_children() -> None:
    """Reap finished workers this process launched (no zombies in the loop)."""
    _CHILDREN[:] = [proc for proc in _CHILDREN if proc.poll() is None]


def _retire(slot: Path) -> None:
    """Free the slot; the logs stay until the next launch."""
    (slot / REQUEST_FILE).unlink(missing_ok=True)


def _live_command(slot: Path) -> CommandRecord | None:
    """The recorded command group when its leader is still that same process."""
    path = slot / COMMAND_FILE
    if not path.exists():
        return None
    record = CommandRecord.model_validate_json(path.read_text(encoding="utf-8"))
    try:
        leader = psutil.Process(record.pgid)
        if leader.create_time() != record.started:
            return None  # the pid was reused
        if leader.status() == psutil.STATUS_ZOMBIE:
            return None
    except psutil.NoSuchProcess:
        return None
    return record


def _marker(slot: Path) -> str | None:
    path = slot / SLOW_MARKER
    return path.read_text(encoding="utf-8") if path.exists() else None


def _breadcrumbs(slot: Path, pid: int | None, orphaned: CommandRecord | None) -> str:
    live = f"live output: tail -f {slot / COMMAND_LOG}"
    if orphaned is None:
        return f"{live}; cancel (not retried): kill -INT {pid}"
    return (
        f"the repair job process is gone but its command {orphaned.argv0}"
        f" (process group {orphaned.pgid}) is still running; {live};"
        f" stop it: kill -TERM -- -{orphaned.pgid}"
    )


def _signal(
    slot: Path,
    request: RepairJobRequest,
    now: datetime,
    orphaned: CommandRecord | None,
) -> None:
    """The one ``repair_job_slow`` page; never kills (ADR-0014)."""
    pid = _read_worker_pid(slot)
    elapsed = int((now - request.started_at).total_seconds())
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            _PAYLOAD_KEY_CLIENT: request.client,
            _PAYLOAD_KEY_TICKET_ID: request.ticket_id,
            _PAYLOAD_KEY_RECIPE: request.recipe,
            _PAYLOAD_KEY_SESSION_ID: request.session_id,
            _PAUSED_STATUS_KEY: SLOW_ATTENTION_REASON,
            _PAYLOAD_KEY_LANE: request.payload_base.get(_PAYLOAD_KEY_LANE),
            "pid": pid,
            "elapsed_seconds": elapsed,
            "orphaned": orphaned is not None,
            "log": str(slot / JOB_LOG),
            "breadcrumbs": _breadcrumbs(slot, pid, orphaned),
        },
        correlation_id=request.ticket_id,
    )
    mark = _MARK_SLOW if orphaned is None else _MARK_ORPHANED
    atomic_write_text(slot / SLOW_MARKER, mark)
    _logger.warning(
        "repair_job_slow client=%s ticket=%s recipe=%s pid=%s elapsed=%s orphaned=%s",
        request.client,
        request.ticket_id,
        request.recipe,
        pid,
        elapsed,
        orphaned is not None,
    )


def _record_finished(
    slot: Path, request: RepairJobRequest, latches: Mapping[str, AttemptLatch]
) -> None:
    result = JobResult.model_validate_json(
        (slot / RESULT_FILE).read_text(encoding="utf-8")
    )
    latch = latches.get(request.recipe)
    if result.saturate and latch is not None:
        latch.saturate(request.latch_key)
    _logger.info(
        "repair_job_harvested client=%s ticket=%s recipe=%s saturate=%s",
        request.client,
        request.ticket_id,
        request.recipe,
        result.saturate,
    )
    _retire(slot)


def _record_lost(
    slot: Path, request: RepairJobRequest, latches: Mapping[str, AttemptLatch]
) -> PostLockJob:
    """A job gone with no result: one failure, then retire; returns the cleanup.

    Before ``push.json`` nothing was disarmed or pushed, so the attempt is
    transient (``repair_job_lost``). After it the push may have landed
    (``push_outcome_unknown``), which saturates the latch.
    """
    pushed = (slot / PUSH_FILE).exists()
    pid = _read_worker_pid(slot)
    who = "repair job" if pid is None else f"repair job (pid {pid})"
    disposition = (
        RepairDisposition.PUSH_OUTCOME_UNKNOWN if pushed else RepairDisposition.JOB_LOST
    )
    emit_job_failure(
        slot, request, disposition, cause=f"{who} ended without writing a result"
    )
    latch = latches.get(request.recipe)
    if pushed and latch is not None:
        latch.saturate(request.latch_key)
    _logger.warning(
        "repair_job_lost client=%s ticket=%s recipe=%s pushed=%s",
        request.client,
        request.ticket_id,
        request.recipe,
        pushed,
    )
    _retire(slot)
    return PostLockJob(
        label=f"{request.label}_cleanup:{request.client}:{request.ticket_id}",
        run=partial(_remove_scratch, request.repo, request.scratch, request.label),
    )


def _harvest_slot(
    slot: Path, latches: Mapping[str, AttemptLatch], now: datetime
) -> PostLockJob | None:
    """Observe one slot and apply its state's action (see the module docstring)."""
    if not (slot / REQUEST_FILE).exists():
        return None
    held = _lock_held_elsewhere(slot)
    try:
        request = read_request(slot)
    except ValueError:
        if held:
            raise
        _logger.warning("repair_job_request_corrupt slot=%s: retired", slot.name)
        _retire(slot)
        return None
    if held:
        elapsed = (now - request.started_at).total_seconds()
        if elapsed > request.slow_after_seconds and _marker(slot) is None:
            _signal(slot, request, now, None)
        return None
    if (slot / RESULT_FILE).exists():
        _record_finished(slot, request, latches)
        return None
    orphaned = _live_command(slot)
    if orphaned is not None:
        if _marker(slot) != _MARK_ORPHANED:
            _signal(slot, request, now, orphaned)
        return None
    return _record_lost(slot, request, latches)


def harvest_repair_jobs(latches: Mapping[str, AttemptLatch]) -> list[PostLockJob]:
    """Apply every finished, lost or slow repair job's outcome (under the lock).

    *latches* maps a recipe name to its in-process latch. Returns the scratch
    cleanup jobs of lost jobs, to be queued ahead of any new launch. Each slot
    is isolated: a bad one is logged and left as it is.
    """
    _poll_children()
    root = jobs_root()
    if not root.is_dir():
        return []
    now = datetime.now(UTC)
    cleanups: list[PostLockJob] = []
    for slot in sorted(path for path in root.iterdir() if path.is_dir()):
        try:
            cleanup = _harvest_slot(slot, latches, now)
        except (OSError, ValueError, CwError, psutil.Error):
            # The slot's own files and paths only; no command output or env.
            _logger.warning(
                "repair_job_state_unreadable slot=%s", slot.name, exc_info=True
            )
            continue
        if cleanup is not None:
            cleanups.append(cleanup)
    return cleanups
