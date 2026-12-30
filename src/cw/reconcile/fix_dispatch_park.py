"""Parked fix-dispatch rows: the two dispositions that keep their handoff.

A fix dispatch normally clears ``pending_fix_dispatch`` on failure and reverts
the row to PENDING, so a fresh REVIEW session re-derives the action list. Two
failures instead PARK the row ``BLOCKED_ON_USER`` and keep the handoff as
evidence for the operator:

- ``fix_dispatch_ref_unresolved`` (#2209): no remote ref's tip equals HEAD.
- ``fix_dispatch_merge_conflict``: merging the base branch would conflict.

A recurrence of either would otherwise loop review -> failed dispatch ->
review, because the generic revert charges no attempt. Parking ends the loop.

This module must not import ``cw.reconcile.fix_dispatch``; that module calls
into here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.models import QueueItemStatus
from cw.queue_rows import _park_running_task_blocked_on_user
from cw.reconcile._shared import (
    _FIX_DISPATCH_MERGE_CONFLICT_REASON,
    _FIX_DISPATCH_REF_UNRESOLVED_REASON,
)

if TYPE_CHECKING:
    from cw.models import PendingFixDispatch, TicketTask

_PARKED_DISPOSITIONS: frozenset[str] = frozenset(
    (_FIX_DISPATCH_REF_UNRESOLVED_REASON, _FIX_DISPATCH_MERGE_CONFLICT_REASON)
)


def is_parked_handoff(task: TicketTask) -> bool:
    """True for a row parked by either fix-dispatch park, keeping its handoff."""
    return (
        task.status == QueueItemStatus.BLOCKED_ON_USER
        and task.disposition in _PARKED_DISPOSITIONS
    )


def park_for_unresolved_ref(
    *,
    ticket_id: str,
    client: str,
    pending: PendingFixDispatch,
    detail: str,
) -> bool:
    """Park the row BLOCKED_ON_USER on an unresolvable remote ref (#2209).

    ``pending_fix_dispatch`` is retained as evidence, not as a resume point:
    ``cw dev-queue requeue`` sets the row PENDING, and the #2142 stale-handoff
    drop then clears the handoff (#2265 decides whether requeue should resume it).

    ``expected_session_id`` is the REVIEW session that recorded the handoff. A
    newer RUNNING claim is a different session, so the park is then a no-op and
    returns False. ``unproductive=False``: the REVIEW round produced a real
    action list, and the failure is infra-side.
    """
    return _park_running_task_blocked_on_user(
        ticket_id=ticket_id,
        client_name=client,
        disposition=_FIX_DISPATCH_REF_UNRESOLVED_REASON,
        breadcrumbs=detail,
        expected_session_id=pending.requested_by_session_id,
        unproductive=False,
    )


def park_for_merge_conflict(
    *,
    ticket_id: str,
    client: str,
    pending: PendingFixDispatch,
    push_branch: str,
    detail: str,
) -> bool:
    """Park the row BLOCKED_ON_USER when the base merge would conflict.

    Nothing is merged or pushed by cw. The breadcrumbs give the operator the
    release order: merge the base in the ticket worktree, commit, push the
    branch, then requeue. An unpushed merge would park again as
    ``fix_dispatch_ref_unresolved``, so the push step is part of the text.
    """
    crumbs = (
        f"{' '.join(detail.split())}; release: merge that base branch in the "
        f"ticket worktree and commit; git push origin HEAD:refs/heads/{push_branch}; "
        f"cw dev-queue requeue {ticket_id} -c {client}"
    )
    return _park_running_task_blocked_on_user(
        ticket_id=ticket_id,
        client_name=client,
        disposition=_FIX_DISPATCH_MERGE_CONFLICT_REASON,
        breadcrumbs=crumbs,
        expected_session_id=pending.requested_by_session_id,
        unproductive=False,
    )
