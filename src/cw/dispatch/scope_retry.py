"""How dispatch closes, defers and reports an open scope drift retry (#4042).

Shared by the pre-spawn gate (:mod:`cw.dispatch.claim.scope_recovery_gate`) and
the routing of a retry worker's result. An observed divergence invalidates the
retry and restores its park. A read that failed leaves the authority open; a
streak of them pages the operator once, 15 minutes in.

Every function mutates the row in memory; the caller holds the queue lock and
saves.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from cw.config import load_state
from cw.dev_queue.lifecycle import transition_task_status
from cw.dev_queue.next_commands import dev_queue_command
from cw.dev_queue.scope_recovery_state import invalidate_scope_retry, load_park_session
from cw.dispatch.claim.events import (
    _record_pre_dispatch_attention_event,
    _sanitize_spawn_error_text,
)
from cw.exceptions import CwError
from cw.models import DispatchSkipReason, QueueItemStatus
from cw.models.scope_recovery import (
    SCOPE_RETRY_STALE_PREFIX,
    SCOPE_RETRY_UNREADABLE_PREFIX,
    WORKER_BOUNDARY_CLOSED_REASON,
    clear_unverified_streak,
    open_retry,
)
from cw.stage_verification.impl_block import IMPL_FAILED

if TYPE_CHECKING:
    from cw.models import Session, TicketTask
    from cw.models.scope_recovery import ScopeRecoveryReceipt, UnverifiedBoundary

_log = logging.getLogger("cw.dispatch")

# How long a retry whose facts could not be read waits for its next claim.
SCOPE_RETRY_DEFER: Final = timedelta(seconds=60)
# How long an unverified streak runs before it pages.
_UNVERIFIED_PAGE_AFTER: Final = timedelta(minutes=15)


def _hot_session(session_id: str) -> Session | None:
    """The session with exactly *session_id* in hot state, else None."""
    try:
        state = load_state()
    except (CwError, OSError, ValueError) as exc:
        _log.warning("session state unreadable for %s: %s", session_id, exc)
        return None
    return next((s for s in state.sessions if s.id == session_id), None)


def _invalidation_breadcrumbs(
    task: TicketTask, receipt: ScopeRecoveryReceipt, reason: str
) -> str:
    breadcrumbs = f"{reason}: retry proof no longer holds; re-read cw dev-queue show"
    if load_park_session(receipt.session_id).session is not None:
        return breadcrumbs
    remove = dev_queue_command("remove", task)
    return (
        f"{breadcrumbs}; the park has no session record, so neither a recovery nor"
        f" a grant applies: {remove}, then re-adopt the PR"
    )


def invalidate_open_scope_retry(task: TicketTask, reason: str) -> None:
    """Invalidate the open retry, restore its park, and report it.

    A row with no open retry is left alone.
    """
    receipt = open_retry(task)
    if receipt is None:
        return
    invalidate_scope_retry(task, reason, hot_session=_hot_session(receipt.session_id))
    _log.warning(
        "scope_retry_invalidated: ticket=%s client=%s reason=%s",
        task.ticket_id,
        task.client,
        reason,
    )
    _record_pre_dispatch_attention_event(
        task,
        task.client,
        task.lane,
        paused_status=SCOPE_RETRY_STALE_PREFIX,
        breadcrumbs=_invalidation_breadcrumbs(task, receipt, reason),
    )


def defer_unverified_retry(
    task: TicketTask, reason: str, *, boundary: UnverifiedBoundary
) -> None:
    """Count one unverified observation of the open retry; page a long streak.

    A streak keeps its start. Its ``worker`` boundary is never overwritten by
    ``dispatch``, and it pages once.
    """
    receipt = open_retry(task)
    if receipt is None:
        return
    now = datetime.now(UTC)
    since = receipt.unverified_since
    if since is None:
        since = receipt.unverified_since = now
        receipt.unverified_boundary = boundary
        receipt.unverified_reported_at = None
    elif boundary == "worker":
        receipt.unverified_boundary = boundary
    if receipt.unverified_reported_at is not None:
        return
    if now - since < _UNVERIFIED_PAGE_AFTER:
        return
    cancel = dev_queue_command("cancel", task)
    _record_pre_dispatch_attention_event(
        task,
        task.client,
        task.lane,
        paused_status=DispatchSkipReason.SCOPE_RETRY_UNVERIFIED.value,
        breadcrumbs=(
            f"retry of {task.ticket_id} unverified since {since.isoformat()}"
            f" ({reason}); nothing is written. Restore the unreadable source"
            " (origin or gh access, the gate script, the plan or the session"
            f" record) for {task.client}; dispatch re-checks automatically, or end"
            f" the retry with `{cancel}`"
        ),
    )
    receipt.unverified_reported_at = now


def _boundary_report(status: str | None, blocker: object) -> tuple[str, str] | None:
    """``(prefix, details)`` of a worker's retry boundary block, else None."""
    if status != "blocked" or not isinstance(blocker, dict):
        return None
    details = blocker.get("details")
    if blocker.get("reason") != IMPL_FAILED or not isinstance(details, str):
        return None
    prefixes = (SCOPE_RETRY_STALE_PREFIX, SCOPE_RETRY_UNREADABLE_PREFIX)
    prefix = next((p for p in prefixes if details.startswith(p)), None)
    return None if prefix is None else (prefix, details)


def end_streak_on_worker_result(
    task: TicketTask, status: str | None, last_result: dict[str, object] | None
) -> None:
    """End the open retry's streak: its worker got past the boundary check.

    Only the unreadable boundary report leaves the streak running.
    """
    receipt = open_retry(task)
    if receipt is None:
        return
    blocker = last_result.get("blocker") if isinstance(last_result, dict) else None
    report = _boundary_report(status, blocker)
    if report is None or report[0] != SCOPE_RETRY_UNREADABLE_PREFIX:
        clear_unverified_streak(receipt)


def route_retry_boundary_block(task: TicketTask, status: str, blocker: object) -> bool:
    """Route a retry worker's boundary block. True iff the row was routed here.

    A stale boundary invalidates the retry. An unreadable one returns the row to
    PENDING, uncharged and refunded, to be claimed again.
    """
    report = _boundary_report(status, blocker)
    if report is None or open_retry(task) is None:
        return False
    prefix, details = report
    if prefix == SCOPE_RETRY_STALE_PREFIX:
        invalidate_open_scope_retry(task, WORKER_BOUNDARY_CLOSED_REASON)
        return True
    transition_task_status(task, QueueItemStatus.PENDING, unproductive=False)
    task.session_id = None
    task.stage_base_ref = None
    # The worker wrote nothing, and the claim gate rereads the head before any
    # later spawn. Left flagged for the session-end re-pin, a row whose origin
    # is unreadable would never be claimed, so never paged.
    task.adopted_repin_due = False
    task.attempts = max(0, task.attempts - 1)
    task.next_eligible_at = datetime.now(UTC) + SCOPE_RETRY_DEFER
    _log.warning(
        "scope_retry_deferred: ticket=%s client=%s reason=%s",
        task.ticket_id,
        task.client,
        SCOPE_RETRY_UNREADABLE_PREFIX,
    )
    defer_unverified_retry(task, _sanitize_spawn_error_text(details), boundary="worker")
    return True
