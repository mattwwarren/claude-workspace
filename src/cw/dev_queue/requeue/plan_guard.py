"""Impl-bypass plan check: can a requeue read the approved plan (#3739)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.dev_queue.lifecycle import _plan_body_signoff_ok, _plan_copy_body
from cw.models import resolve_feature_branch
from cw.worktree import _checked_out_branch, worktree_path_for

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask


def _impl_bypass_worktree_path(task: TicketTask, client_cfg: ClientConfig) -> Path:
    """Worktree path the impl-bypass guard would find for ``task``.

    Single source for the branch-name/worktree-path formula shared by
    :func:`_impl_bypass_plan_available` (which uses it to check for
    ``.cw/plan.md``) and the guard's own error message in
    :func:`_apply_requeue_stage` (which cites the same path in its refusal
    text) -- keeps the two from drifting independently. See GitHub #1681.
    """
    branch = resolve_feature_branch(task.ticket_id, client_cfg, task)
    return worktree_path_for(client_cfg, branch)


def _impl_bypass_plan_available(task: TicketTask, client_cfg: ClientConfig) -> bool:
    """True iff a signed-off plan is available for a forward bypass to IMPL.

    Reads ``.cw/plan.md`` in the ticket's own worktree, located with the same
    primitives :func:`cw.worktree.create_worktree` uses to decide reuse versus
    rebuild (#1681), then cw's durable plan copy. A missing worktree, one on a
    foreign branch, and a missing or unsigned file all fall through to the copy.
    A ticket comment releases nothing (#4654).
    """
    branch = resolve_feature_branch(task.ticket_id, client_cfg, task)
    wt_path = _impl_bypass_worktree_path(task, client_cfg)
    if wt_path.exists() and _checked_out_branch(wt_path) == branch:
        plan_path = wt_path / ".cw" / "plan.md"
        try:
            body = plan_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            body = None
        if body is not None and _plan_body_signoff_ok(body):
            return True
    copy = _plan_copy_body(task)
    return copy is not None and _plan_body_signoff_ok(copy)
