"""Run a client's ``worktree_setup`` commands before a worker spawns (#4445).

Opt-in and operator-declared: ``ClientConfig.worktree_setup`` holds argv lists,
run in order in the ticket's worktree once per worktree. The run-once core is
:func:`cw.worktree_setup.prepare_worktree`, shared with ``cw worktree setup``.

The commands run on the dispatch-loop thread with no timeout (ADR-0014) and
with no lock held, so the row can be cancelled or claimed again meanwhile. The
claim is therefore re-checked afterwards, whether the commands passed or not.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw._git import git_clean_env
from cw.dev_queue import dev_queue_lock, load_dev_queue
from cw.exceptions import WorktreeSetupClaimLostError, WorktreeSetupError
from cw.queue_rows import _find_running_row
from cw.worktree_setup import prepare_worktree

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask


def run_worktree_setup(task: TicketTask, client: ClientConfig, worktree: Path) -> None:
    """Prepare *worktree* with the client's commands; a no-op when none are set.

    Raises :class:`WorktreeSetupClaimLostError` when *task*'s claim no longer
    holds its row afterwards, else :class:`WorktreeSetupError` when a command
    failed or could not run. The messages never carry command output.
    """
    if not client.worktree_setup:
        return
    setup = prepare_worktree(
        client.worktree_setup,
        worktree,
        label=f"{client.name}/{task.ticket_id}",
        env=git_clean_env(),
    )
    if not setup.attempted:
        return
    if not _claim_holds(task, client):
        msg = (
            f"{client.name}/{task.ticket_id} was cancelled or claimed again while"
            " worktree_setup ran"
        )
        raise WorktreeSetupClaimLostError(msg)
    if setup.failure is not None:
        raise WorktreeSetupError(setup.failure)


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
