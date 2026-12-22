"""Shared setup for tests that route a sentinel under ``sessions_lock`` (ADR-0019).

Every route through ``_apply_sentinel_to_task`` may run with ``sessions_lock``
held, so these tests need a real client, a real linked worktree at the derived
path and a seeded queue row. Moved from
``tests/test_stage_failure_lock_discipline.py`` (#4053) when the stage-advance
gates needed the same setup (#4230).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.config import get_client
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.models import DevQueueStore, QueueItemStatus, Stage, TicketTask
from cw.models.branch import resolve_feature_branch
from cw.worktree import worktree_path_for
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.git_repos import git_in
from tests._shared.session_seeding import _make_ticket_task, _seed_daemon_session

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from cw.models import Session
    from tests._lock_invariants import LockTrace

CLIENT = "acme"
TICKET = "GEN-1"
_SID = "stage5a01"


def assert_no_subprocess(trace: LockTrace) -> None:
    """*trace* saw no subprocess and no other lock violation."""
    assert trace.subprocess_calls() == ()
    trace.assert_clean()


def setup_routing(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    tmp_config_dir: Path,
    *,
    stage: Stage,
    client_extra: Mapping[str, object] | None = None,
) -> tuple[Path, Path, Session]:
    """Real client, real linked worktree at the derived path, RUNNING *stage* row.

    Returns ``(repo, wt, session)``: the main checkout, the linked worktree on
    the ticket's branch, and the daemon session a lock holder would route.
    """
    repo = make_git_repo("acme-ws")
    write_clients_yaml(
        ClientSpec(
            CLIENT,
            workspace_path=repo,
            worktree_base=tmp_path / "wts",
            default_branch="main",
            extra=client_extra or {},
        )
    )
    client = get_client(CLIENT)
    branch = resolve_feature_branch(TICKET, client)
    wt = worktree_path_for(client, branch)
    wt.parent.mkdir(parents=True, exist_ok=True)
    git_in(repo, "worktree", "add", "-b", branch, str(wt))

    seed_row(stage)
    sess = _seed_daemon_session(
        tmp_path,
        tmp_config_dir,
        session_id=_SID,
        client=CLIENT,
        name=f"{CLIENT}/auto-dev/{TICKET}",
        surface_ref="abc12345",
    )
    return repo, wt, sess


def seed_row(stage: Stage, **fields: object) -> None:
    """Replace the queue with one RUNNING row at *stage*; *fields* override it.

    Separate from :func:`setup_routing` because some fields (a marker sha, a
    stamped worktree) are only known once the worktree exists.
    """
    overrides: dict[str, object] = {
        "status": QueueItemStatus.RUNNING,
        "session_id": _SID,
        "stage": stage,
        "attempts": 1,
        **fields,
    }
    task = _make_ticket_task(ticket_id=TICKET, client=CLIENT, **overrides)
    save_dev_queue(DevQueueStore(tasks=[task]))


def queued_row() -> TicketTask:
    """The seeded row as persisted."""
    return next(t for t in load_dev_queue().tasks if t.ticket_id == TICKET)
