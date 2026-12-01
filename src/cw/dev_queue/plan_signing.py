"""Plan approval stamping and returned-plan signing (#4042).

Owns ``_stamp_plan_approval`` (moved from ``approval``), the one writer of the
tracker-neutral plan-approval fact. Imports nothing from ``approval``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.models import PLAN_DRAFT_FINGERPRINT_KEY, Stage
from cw.plan_fingerprint import is_plan_draft_fingerprint

if TYPE_CHECKING:
    from cw.models import Session, TicketTask


_log = logging.getLogger(__name__)


def _stamp_plan_approval(
    task: TicketTask, from_stage: str, session: Session
) -> str | None:
    """Record the tracker-neutral plan-approval fact (schema v35/v36).

    Stamped on BOTH the #968 same-stage re-park and the direct advance, since
    either means the operator (or an enabled gate recipe) released this row's
    ``plan_pending_approval`` gate. ``spawn.py`` threads it into the worker's
    ``queue_metadata`` so ``auto-dev-plan.md``'s Checkpoint 1 can honor it as
    approval evidence on a tracker the GitHub-only ``--post-marker`` comment
    never reaches (Linear). Runs before ``save_dev_queue`` so it lands in the
    same durable write as the status transition. Extracted from
    ``_approve_ticket_locked`` to keep that function under the PLR0915
    statement ceiling, like its sibling helpers above.

    The v36 companion ``plan_approved_fingerprint`` (#2102) is read from the
    approving session's sentinel and stamped in the same branch, binding the
    approval to the draft the operator actually read. Both writes are gated on
    the PLAN stage together: a fingerprint without a timestamp records an
    approval that never happened, and a timestamp without a fingerprint is the
    unbound approval this field exists to eliminate. A sentinel that omits the
    key (pre-#2102 producer) stamps None — recorded absence, not a wildcard.

    Returns what THIS call stamped, which is what the caller reports back under
    ``plan_approved_fingerprint``: None on every non-PLAN path, where reading
    the field off the row instead would report whatever some *earlier* plan
    approval left there as though this approval had bound it.
    """
    if from_stage != Stage.PLAN.value:
        return None
    task.plan_approved_at = datetime.now(UTC)
    fingerprint = (session.last_result or {}).get(PLAN_DRAFT_FINGERPRINT_KEY)
    if isinstance(fingerprint, str) and not is_plan_draft_fingerprint(fingerprint):
        # #2382: a malformed digest is recorded absence, never a binding. The
        # schema now rejects this shape on every door write, so this only
        # fires for a `last_result` persisted before that validator shipped.
        _log.warning(
            "approve: session %s sentinel plan_draft_fingerprint is not a "
            "64-character lowercase hex digest (got %d characters); "
            "stamping plan_approved_fingerprint=None",
            session.id,
            len(fingerprint),
        )
        fingerprint = None
    task.plan_approved_fingerprint = (
        fingerprint if isinstance(fingerprint, str) else None
    )
    return task.plan_approved_fingerprint
