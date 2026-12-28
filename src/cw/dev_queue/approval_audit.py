"""Persist an approval and record its gate-release audit event.

Split out of ``approval`` (#4420) for module size. ``_save_approval_and_audit``
saves the approved row, then emits the #1617 ``dispatch.scope_routing_decision``
event best-effort: the row is the authority finalize reads.

Layering: imports ``lifecycle`` and ``storage``; ``approval`` imports this module
at module level and this module never imports it back. The caller passes the
``rule`` and tier fields that ``cw.dispatch`` resolves, so this module does not
reach into ``cw.dispatch`` (the ``dev_queue`` to ``dispatch`` cycle).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.dev_queue.lifecycle import _review_approval_snapshot
from cw.dev_queue.storage import save_dev_queue
from cw.events import record_event
from cw.exceptions import CwError
from cw.models import OrchestratorEventType

if TYPE_CHECKING:
    from cw.models import DevQueueStore, TicketTask
    from cw.models.gate_release import GateRelease

_log = logging.getLogger(__name__)


def _record_approve_scope_routing_decision(
    ticket_id: str,
    client_name: str,
    task: TicketTask,
    scope_routing: dict[str, str | None],
    *,
    finalize_held: bool,
    awaiting_signoff: bool,
    plan_requeued: bool,
    review_stamp: tuple[str, str | None, dict[str, str | None]] | None,
) -> None:
    """Emit the #1617 scope-routing audit event for the gate-release site (D4).

    ``review_stamp`` (#2767) is the ``(approver_kind, reviewed_sha, before)``
    tuple :func:`_stamp_review_approval` recorded in this call, or None. It
    lands in the payload as the approval's before/after values, with the
    compact ``approver_kind`` / ``reviewed_sha`` fields retained for consumers.
    ``_stage_regress`` clears the row's record, so this event is the durable
    trace of who approved which reviewed head.

    Extracted from ``_approve_ticket_locked`` to keep that function under the
    PLR0912/PLR0915 branch/statement ceilings. ``scope_routing`` holds the
    ``sentinel_tier``, ``resolved_tier`` and ``rule`` fields, which the caller
    (``approval._gate_release_scope_routing``) sources from the owning session's
    ``last_result``. ``disposition`` is a literal describing which of the
    caller's four branches actually fired -- NOT ``task.disposition``, since
    the ``finalize_held`` branch performs no mutation at all (the row stays
    parked exactly as it is), so ``task.disposition`` would not reflect it.

    The ``"finalize_hold_branch"``/``"signoff_branch"`` literals below are
    deliberately spelled distinct from
    ``dispositions.FINALIZE_GATE_HELD_DISPOSITION``
    (``"finalize_gate_held"``)/``dispositions.SIGNOFF_GATE_DISPOSITION``
    (``"signoff_gate"``) -- this function's four branches describe *which
    code path fired inside* ``_approve_ticket_locked``, a different semantic
    axis from ``task.disposition`` at the ``routing.py`` sites, and reusing
    those constants directly would collapse that distinction. See Checkpoint
    3a review, #1617.
    """
    if finalize_held:
        disposition = "finalize_hold_branch"
    elif awaiting_signoff:
        disposition = "signoff_branch"
    elif plan_requeued:
        disposition = "plan_requeued"
    else:
        disposition = "advanced"
    record_event(
        OrchestratorEventType.SCOPE_ROUTING_DECISION,
        {
            "ticket_id": ticket_id,
            "client": client_name,
            "scope_hint": task.scope_hint,
            **scope_routing,
            "disposition": disposition,
            "approver_kind": review_stamp[0] if review_stamp else None,
            "reviewed_sha": review_stamp[1] if review_stamp else None,
            "review_approval_before": (
                review_stamp[2] if review_stamp else _review_approval_snapshot(task)
            ),
            "review_approval_after": _review_approval_snapshot(task),
        },
        correlation_id=ticket_id,
    )


def _save_approval_and_audit(
    store: DevQueueStore,
    ticket_id: str,
    client_name: str,
    task: TicketTask,
    scope_routing: dict[str, str | None],
    *,
    finalize_held: bool,
    awaiting_signoff: bool,
    plan_requeued: bool,
    review_stamp: tuple[str, str | None, dict[str, str | None]] | None,
    release: GateRelease | None,
) -> bool:
    """Persist an approval, then emit its gate-release audit event best-effort.

    The queue row's recorded approval is the authority finalize reads; the
    audit event is secondary and follows the state change, like
    ``lane.config_changed``. A failed emission is logged and reported through
    the return value (False) -- a persisted approval is never undone because
    its event could not be written.

    *release* is the gate recipe's record of what it released, or None for a
    human approval. It is appended to the row's ``gate_releases`` in the same
    save as the approval, so the row never shows one without the other. A
    ``finalize_held`` no-op released nothing and records nothing.

    Returns:
        True when the audit event was recorded, False when it was not.
    """
    if release is not None and not finalize_held:
        task.gate_releases.append(release)
    save_dev_queue(store)
    try:
        _record_approve_scope_routing_decision(
            ticket_id,
            client_name,
            task,
            scope_routing,
            finalize_held=finalize_held,
            awaiting_signoff=awaiting_signoff,
            plan_requeued=plan_requeued,
            review_stamp=review_stamp,
        )
    except (OSError, ValueError, CwError):
        _log.warning(
            "approve: approval recorded but the gate-release audit event failed"
            " for %s/%s",
            client_name,
            ticket_id,
            exc_info=True,
        )
        return False
    return True
