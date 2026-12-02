"""RUNNING-task wedge detectors for ``cw doctor`` (classes 2, 3 and 4).

RUNNING queue tasks with no live session (class-2), with an already
COMPLETED session (class-3), and whose branch is pushed while the queue still
says RUNNING (class-4, ``wedge/repo-ahead-of-queue``, advisory only). The only
submodule that reads ``run_git``; reaches GitHub through
:func:`cw.gh.pr_exists_for_branch`. Imports no sibling. Split out of the flat
``doctor/wedge.py`` (#2164).
"""

from __future__ import annotations

import subprocess as _sp
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import yaml
from pydantic import ValidationError

from cw._git import run_git
from cw.config import state_file
from cw.doctor import _deps
from cw.doctor._shared import WedgeFinding
from cw.exceptions import CwError
from cw.gh import pr_exists_for_branch
from cw.models import QueueItemStatus, SessionStatus, resolve_feature_branch
from cw.queue_rows import _is_backstop_exempt
from cw.reconcile import SPAWN_GRACE_SECONDS
from cw.reconcile.tasks.backstops import (
    _completion_pending,
    _pending_completion_session_ids,
)

if TYPE_CHECKING:
    from cw.models import ClientConfig, CwState, DevQueueStore, Session, TicketTask


def _check_wedge_task_running_no_session(
    state: CwState,
    queue: DevQueueStore,
) -> list[WedgeFinding]:
    """Detect RUNNING queue tasks with no associated live session.

    Skips tasks within SPAWN_GRACE_SECONDS of creation — newly spawned
    tasks have not yet registered their session_id. Skips a row the reconcile
    backstops exempt (a fix-loop handoff or an in-flight usage-limit act,
    #3963): reconcile owns it.
    """
    findings: list[WedgeFinding] = []
    _live = {SessionStatus.ACTIVE, SessionStatus.IDLE}
    live_session_ids = {s.id for s in state.sessions if s.status in _live}
    now = datetime.now(UTC)
    for task in queue.tasks:
        if task.status != QueueItemStatus.RUNNING or _is_backstop_exempt(task):
            continue
        if task.session_id is None:
            created = task.created_at
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            if (now - created).total_seconds() < SPAWN_GRACE_SECONDS:
                continue
            findings.append(
                WedgeFinding(
                    wedge_class="wedge/task-running-no-session",
                    session_id=None,
                    ticket_id=task.ticket_id,
                    recipe=(
                        "Queue task RUNNING with no matching session. "
                        "Run: cw doctor --reap to revert task to PENDING."
                    ),
                    state_file=str(state_file()),
                    client=task.client,
                )
            )
        elif task.session_id not in live_session_ids:
            # session_id set but points to a non-live session (missing from
            # state, TIMED_OUT, etc.).
            # _check_wedge_task_running_completed_session handles COMPLETED.
            # BACKGROUNDED is excluded: the session is intentionally paused
            # and will resume — flagging it as a wedge is a false positive.
            session_by_id_local = {s.id: s for s in state.sessions}
            sess = session_by_id_local.get(task.session_id)
            _non_wedge = {SessionStatus.COMPLETED, SessionStatus.BACKGROUNDED}
            if sess is None or sess.status not in _non_wedge:
                findings.append(
                    WedgeFinding(
                        wedge_class="wedge/task-running-no-session",
                        session_id=task.session_id,
                        ticket_id=task.ticket_id,
                        recipe=(
                            "Queue task RUNNING with no matching session. "
                            "Run: cw doctor --reap to revert task to PENDING."
                        ),
                        state_file=str(state_file()),
                        client=task.client,
                    )
                )
    return findings


def _check_wedge_task_running_completed_session(
    state: CwState,
    queue: DevQueueStore,
) -> list[WedgeFinding]:
    """Detect RUNNING queue tasks whose session is already COMPLETED.

    Skips a row the reconcile backstops exempt (a live fix-loop handoff, #3963),
    and a row whose completed session's completion event the dispatch cursor
    has not consumed yet (#3842): the consumer still routes that result, so a
    revert here would drop it. The pending ids are read lazily, only once a
    RUNNING row points at a COMPLETED session.
    """
    findings: list[WedgeFinding] = []
    session_by_id = {s.id: s for s in state.sessions}
    pending_ids: frozenset[str] | None = None
    for task in queue.tasks:
        if (
            task.status != QueueItemStatus.RUNNING
            or task.session_id is None
            or _is_backstop_exempt(task)
        ):
            continue
        session = session_by_id.get(task.session_id)
        if session is None or session.status != SessionStatus.COMPLETED:
            continue
        if pending_ids is None:
            pending_ids = _pending_completion_session_ids()
        if _completion_pending(session, pending_ids):
            continue
        findings.append(
            WedgeFinding(
                wedge_class="wedge/task-running-completed-session",
                session_id=task.session_id,
                ticket_id=task.ticket_id,
                recipe=(
                    "Queue task RUNNING but its session is already COMPLETED. "
                    "Run: cw doctor --reap to revert task to PENDING."
                ),
                state_file=str(state_file()),
                client=task.client,
            )
        )
    return findings


def _resolve_wedge_branch(
    task: TicketTask,
    session_by_id: dict[str, Session],
    clients: dict[str, ClientConfig],
) -> str:
    """Branch for a wedge check: the session's branch, else the row's branch.

    Falls back to :func:`cw.models.resolve_feature_branch`: the row's recorded
    branch, else ``<prefix>/<ticket>`` (``dev`` when the client is unknown),
    mirroring what the staged pipeline provisions and pushes (#712, #2948).
    """
    if task.session_id is not None:
        session = session_by_id.get(task.session_id)
        if session is not None and session.branch:
            return session.branch
    return resolve_feature_branch(task.ticket_id, clients.get(task.client), task)


def _check_wedge_repo_ahead(
    state: CwState,
    queue: DevQueueStore,
) -> list[WedgeFinding]:
    """Detect RUNNING tasks whose branch is pushed to remote but queue not updated.

    Uses ``git ls-remote`` to check if the branch exists on the remote and
    ``gh pr list`` to determine whether a PR is open. Advisory only — no
    automatic reap.
    """
    findings: list[WedgeFinding] = []
    session_by_id = {s.id: s for s in state.sessions}
    # A broken clients.yaml must not crash the doctor run; degrade to no
    # clients and fall back to the default feature-branch prefix below
    # (mirrors the guard around load_clients in run_doctor).
    try:
        clients = _deps.load_clients()
    except (OSError, yaml.YAMLError, CwError, ValidationError):
        clients = {}
    for task in queue.tasks:
        if task.status != QueueItemStatus.RUNNING:
            continue
        if task.worktree_path is None:
            continue
        # Branch resolution: prefer session branch, fallback to the row's
        # branch (its recorded branch, else <prefix>/<ticket>, e.g. dev/662 —
        # what the staged pipeline provisions and pushes, #712, #2948).
        branch = _resolve_wedge_branch(task, session_by_id, clients)
        # Get remote URL from worktree
        try:
            remote_result = run_git(
                ["-C", str(task.worktree_path), "remote", "get-url", "origin"],
                capture_output=True,
                check=False,
            )
            if remote_result.returncode != 0:
                continue
            remote_url = remote_result.stdout.strip()
        except OSError:
            continue
        # Check if branch exists on remote
        try:
            ls_result = run_git(
                ["ls-remote", remote_url, f"refs/heads/{branch}"],
                capture_output=True,
                check=False,
                timeout=10,
            )
            if ls_result.returncode != 0 or not ls_result.stdout.strip():
                continue
        except (OSError, _sp.TimeoutExpired):
            continue
        # Check PR status via gh CLI, scoped to the task's own worktree so a
        # multi-client host cannot answer for the wrong repo (#2798).
        recipe: str
        open_pr = pr_exists_for_branch(branch, cwd=task.worktree_path).open_pr
        # ``cw spawn complete`` takes a session id, not a ticket id; a RUNNING
        # task may legally have none recorded, so leave a fillable placeholder.
        sid = task.session_id or "<session_id>"
        if not open_pr:
            recipe = (
                f"Branch {branch} is ahead of main with no open PR. "
                f"Suggested: open the PR, then cw spawn complete {sid} "
                "--status shipped."
            )
        else:
            recipe = (
                f"Branch {branch} has OPEN PR but queue still RUNNING. "
                f"Suggested: cw spawn complete {sid} --status shipped."
            )
        findings.append(
            WedgeFinding(
                wedge_class="wedge/repo-ahead-of-queue",
                session_id=task.session_id,
                ticket_id=task.ticket_id,
                recipe=recipe,
                state_file=str(state_file()),
                client=task.client,
            )
        )
    return findings
