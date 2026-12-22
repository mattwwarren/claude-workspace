"""Run a client's ``worktree_setup`` commands before a worker spawns (#4445).

Opt-in and operator-declared: ``ClientConfig.worktree_setup`` holds argv lists,
run in order in the ticket's worktree once per worktree. A marker under
``.cw/`` holds a digest of the commands, so a later stage in the same worktree
skips them and an edited list runs again.

The commands run on the dispatch-loop thread with no timeout (ADR-0014) and
with no lock held, so the row can be cancelled or claimed again meanwhile. The
claim is therefore re-checked afterwards, whether the commands passed or not.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import TYPE_CHECKING, Final

from cw._git import git_clean_env
from cw.declared_command import CommandWatch, run_declared_command
from cw.dev_queue import dev_queue_lock, load_dev_queue
from cw.exceptions import WorktreeSetupClaimLostError, WorktreeSetupError
from cw.queue_rows import _find_running_row

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger("cw.dispatch")

_MARKER_RELATIVE_PATH: Final = ".cw/worktree-setup.done"
_LOG_RELATIVE_PATH: Final = ".cw/worktree-setup.log"


def run_worktree_setup(task: TicketTask, client: ClientConfig, worktree: Path) -> None:
    """Prepare *worktree* with the client's commands; a no-op when none are set.

    Raises :class:`WorktreeSetupClaimLostError` when *task*'s claim no longer
    holds its row afterwards, else :class:`WorktreeSetupError` when a command
    failed or could not run. The messages never carry command output.
    """
    if not client.worktree_setup:
        return
    digest = hashlib.sha256(json.dumps(client.worktree_setup).encode()).hexdigest()
    marker = worktree / _MARKER_RELATIVE_PATH
    try:
        if _recorded_digest(marker) == digest:
            return
        marker.parent.mkdir(exist_ok=True)
        # Why: a failed run of edited commands can undo what the old ones set
        # up, so the old digest must not vouch for the worktree any more.
        marker.unlink(missing_ok=True)
        failure = _run_commands(task, client, worktree)
        if failure is None:
            marker.write_text(digest, encoding="utf-8")
    except OSError as exc:
        failure = f"worktree_setup files under {marker.parent} are unusable: {exc}"
    if not _claim_holds(task, client):
        msg = (
            f"{client.name}/{task.ticket_id} was cancelled or claimed again while"
            " worktree_setup ran"
        )
        raise WorktreeSetupClaimLostError(msg)
    if failure is not None:
        raise WorktreeSetupError(failure)


def _recorded_digest(marker: Path) -> str | None:
    try:
        return marker.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None


def _run_commands(task: TicketTask, client: ClientConfig, worktree: Path) -> str | None:
    """Run every command in order; the failure message of the first that fails."""
    log_path = worktree / _LOG_RELATIVE_PATH
    ticket = f"{client.name}/{task.ticket_id}"
    total = len(client.worktree_setup)
    for index, argv in enumerate(client.worktree_setup, start=1):
        # argv[0] only: later arguments may hold a credential.
        position = f"{index}/{total} ({argv[0]})"

        def _log_start(pgid: int, _argv0: str, position: str = position) -> None:
            _log.info(
                "dispatch: worktree_setup for %s started command %s pgid=%d log=%s",
                ticket,
                position,
                pgid,
                log_path,
            )

        started = time.monotonic()
        try:
            outcome = run_declared_command(
                argv,
                cwd=worktree,
                env=git_clean_env(),
                timeout=None,
                watch=CommandWatch(output_path=log_path, on_start=_log_start),
            )
        except OSError as exc:
            return f"worktree_setup command {position} did not run: {exc}"
        _log.info(
            "dispatch: worktree_setup for %s finished command %s exit=%s elapsed=%.1fs",
            ticket,
            position,
            outcome.returncode,
            time.monotonic() - started,
        )
        if outcome.returncode != 0:
            return (
                f"worktree_setup command {position} exit {outcome.returncode};"
                f" output in {log_path}"
            )
    return None


def _claim_holds(task: TicketTask, client: ClientConfig) -> bool:
    """Whether *task*'s own claim still holds its RUNNING row."""
    with dev_queue_lock():
        row = _find_running_row(
            load_dev_queue(),
            task.ticket_id,
            client.name,
            created_at=task.created_at,
        )
    return row is not None and (
        row.attempts == task.attempts
        and row.claimed_at == task.claimed_at
        and row.session_id == task.session_id
    )
