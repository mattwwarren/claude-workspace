"""What a PLAN park's attention event says about a missing ticket comment (#4601).

A PLAN session posts its own plan, so cw cannot post it when that failed; and no
turn authors a ledger decision park. Either way whoever is asked to approve or
answer cannot see the text on the ticket, and the event's breadcrumb says so.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from cw.executor import stage_runs_on_codex
from cw.models import Stage
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH
from cw.plan_review import DECISION_PARK_UNPOSTED_PREFIX
from cw.stage_verification.plan_gates import PLAN_PENDING_APPROVAL

if TYPE_CHECKING:
    from cw.models import ClientConfig, TicketTask


def _reported_no_post(
    task: TicketTask,
    last_result: dict[str, object],
    clients: dict[str, ClientConfig],
) -> bool:
    """Whether a codex PLAN result names no comment. Only that backend must."""
    client = clients.get(task.client)
    return (
        task.stage == Stage.PLAN
        and client is not None
        and stage_runs_on_codex(task, client)
        and not last_result.get("posted_comment_ids")
    )


def _draft_path(task: TicketTask, last_result: dict[str, object]) -> Path:
    worktree = last_result.get("worktree_path") or task.worktree_path
    if worktree is None:
        return PLAN_DRAFT_RELATIVE_PATH
    return Path(str(worktree)) / PLAN_DRAFT_RELATIVE_PATH


def approval_breadcrumbs(
    task: TicketTask,
    last_result: dict[str, object] | None,
    clients: dict[str, ClientConfig],
) -> str:
    """Where to read a plan awaiting approval that is not on the ticket, or ``""``."""
    if last_result is None or last_result.get("status") != PLAN_PENDING_APPROVAL:
        return ""
    if not last_result.get("post_failure_reason") and not _reported_no_post(
        task, last_result, clients
    ):
        return ""
    return f"plan is not on the ticket: {_draft_path(task, last_result)}"


def decision_park_breadcrumbs(
    task: TicketTask, last_result: dict[str, object] | None
) -> str:
    """The command that prints an unposted decision park, or ``""``."""
    friction = (last_result or {}).get("friction_highlights")
    if not isinstance(friction, list) or not any(
        str(line).startswith(DECISION_PARK_UNPOSTED_PREFIX) for line in friction
    ):
        return ""
    return (
        "the decision park is not on the ticket: print it with `cw plan-comment "
        f"{task.ticket_id} -c {task.client} --decision-park`, then post it"
    )


__all__ = ["approval_breadcrumbs", "decision_park_breadcrumbs"]
