"""Records of the plan scope drift recovery of an adopted row (GitHub #4042).

``cw dev-queue recover-plan-scope-drift`` recovers an adopted row parked
``plan_scope_drift`` at IMPL without granting any file: either by returning it
to PLAN, where the new plan waits for an operator signature, or by re-running
IMPL on the unchanged signed plan once its external blocker merged. The row
keeps the signature, the hold and one receipt per applied transition.

The receipt holds no file content: ``.cw/archive/scope-replan-<transition_id>/``
owns the archived files and ``ScopeRecoveryReceipt.archived`` references them.

Authority of an open retry closes only through the mutators below. They mutate
the row in memory; the caller saves it under ``dev_queue_lock``.

Its own small module (the ``scope_grant`` precedent) so ``next_commands``,
routing and the claim gate can import the pure helpers without a cycle through
``cw.dev_queue``. Not re-exported from ``cw.models``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import TYPE_CHECKING, Final, Literal, NamedTuple

from pydantic import AwareDatetime, BaseModel, Field

from cw.models.enums import Stage
from cw.models.orchestrator_config.constants import (
    CLAUDE_NATIVE_BACKEND,
    CODEX_BACKEND,
)
from cw.models.review_feedback import ReviewFeedback
from cw.models.scope_grant import ScopeGrant

if TYPE_CHECKING:
    from datetime import datetime

    from cw.models.tasks import TicketTask

_log = logging.getLogger(__name__)

# A returned plan was blocked from a stage it may not enter while unsigned.
PLAN_SIGNATURE_HOLD_DISPOSITION: Final = "plan_signature_hold"
# A replan receipt's archive of the returned plan files could not be finished.
SCOPE_ARCHIVE_INCOMPLETE_DISPOSITION: Final = "scope_archive_incomplete"
# The lane no longer declares the stage a recovered row needs.
STAGE_UNAVAILABLE_DISPOSITION: Final = "stage_unavailable"

# Backends whose PLAN stage runs the review stations a returned plan needs.
PLAN_REVIEW_BACKENDS: Final[frozenset[str]] = frozenset(
    {CLAUDE_NATIVE_BACKEND, CODEX_BACKEND}
)
# Backends whose IMPL stage checks the retry boundary before it writes.
RETRY_IMPL_BACKENDS: Final[frozenset[str]] = frozenset(
    {CLAUDE_NATIVE_BACKEND, CODEX_BACKEND}
)

# The prefixes a worker's boundary check starts its blocker details with: the
# head or base was read and differs, or a read failed.
SCOPE_RETRY_STALE_PREFIX: Final = "scope_retry_stale"
SCOPE_RETRY_UNREADABLE_PREFIX: Final = "scope_retry_unreadable"
# Why a retry closed from its worker's boundary report was invalidated.
WORKER_BOUNDARY_CLOSED_REASON: Final = "worker_boundary"

_RETRY_ACTION: Final = "retry-original-plan"

ScopeRecoveryAction = Literal["replan", "retry-original-plan"]
ScopeRecoveryState = Literal["pending", "settled", "invalidated"]
PlanSignatureMechanism = Literal["operator", "recipe"]
UnverifiedBoundary = Literal["dispatch", "worker"]


class PlanSignature(BaseModel):
    """The approval record of one reviewed plan on an adopted row.

    ``scope_policy`` is ``None`` when the scope gate was unavailable at signing.
    """

    # NOT extra=forbid - persisted/runtime state, see #1200
    plan_fingerprint: str
    files: list[str] = Field(min_length=1)
    worktree: str
    review_policy: str
    scope_policy: str | None
    mechanism: PlanSignatureMechanism
    actor: str
    human_required: bool
    signed_at: AwareDatetime


class ScopeBlockerBinding(BaseModel):
    """One park episode a merge prerequisite was recorded as the sole blocker of.

    ``bound_base_oid`` is the base tip read when the binding was recorded, so it
    stays historical after the base moves.
    """

    # NOT extra=forbid - persisted/runtime state, see #1200
    session_id: str
    parked_at: AwareDatetime
    blocker_digest: str
    head_sha: str
    base_branch: str
    bound_base_oid: str
    plan_fingerprint: str
    fence: list[str]
    park_extra_files: list[str]
    actor: str
    bound_at: AwareDatetime


class PlanSignatureHold(BaseModel):
    """A returned plan that waits for an operator signature.

    Everything after ``applied_at`` is ``None`` until plan review records the
    reviewed text and an operator signs it.
    """

    # NOT extra=forbid - persisted/runtime state, see #1200
    transition_id: str
    applied_at: AwareDatetime
    reviewed_fingerprint: str | None = None
    reviewed_session_id: str | None = None
    signed_at: AwareDatetime | None = None
    signed_fingerprint: str | None = None
    signed_by: str | None = None


class ScopeRetryProof(BaseModel):
    """The evidence that a merged blocker cleared a scope drift park.

    ``proof_base_oid`` is the base tip read for the proof; each fork is that
    base's merge-base with the head. ``proof_extra_files`` is always known, so
    ``[]`` means none.
    """

    # NOT extra=forbid - persisted/runtime state, see #1200
    blocker_repo: str
    blocker_pr: int
    base_branch: str
    bound_base_oid: str
    proof_base_oid: str
    bound_fork_oid: str
    proof_fork_oid: str
    blocker_head_oid: str
    merge_commit: str
    plan_fingerprint: str
    review_policy: str
    scope_policy: str
    proof_extra_files: list[str]


class ScopeMeasurement(NamedTuple):
    """The installed scope gate's verdict on one plan and touched-file list."""

    triggered: bool
    extra_files: tuple[str, ...]


class ReplacedAuthority(BaseModel):
    """The row authority a replan cleared, retained on its receipt."""

    # NOT extra=forbid - persisted/runtime state, see #1200
    plan_approved_at: AwareDatetime | None = None
    plan_approved_fingerprint: str | None = None
    plan_signature: PlanSignature | None = None
    scope_grants: list[ScopeGrant] = Field(default_factory=list)
    review_feedback: ReviewFeedback | None = None


class ArchivedArtifact(BaseModel):
    """One ``.cw/`` entry a replan archives; ``sha256`` is set for plan files."""

    # NOT extra=forbid - persisted/runtime state, see #1200
    name: str
    sha256: str | None = None


class ScopeRecoveryReceipt(BaseModel):
    """One applied recovery transition, kept on the row for good.

    A replan is ``pending`` while its archive is incomplete, then ``settled``. A
    retry is ``pending`` while its authority is open, ``settled`` once the row
    passes IMPL or completes, and ``invalidated`` only when it is closed while
    open. ``park_extra_files`` is ``None`` when unknown; ``[]`` never stands
    for unknown. ``replaced`` and ``archived`` belong to a replan, ``proof`` to
    a retry. The three ``unverified_*`` fields describe the open unverified
    streak of an open retry.
    """

    # NOT extra=forbid - persisted/runtime state, see #1200
    transition_id: str
    action: ScopeRecoveryAction
    client: str
    ticket_id: str
    row_created_at: AwareDatetime
    state: ScopeRecoveryState
    closed_reason: str | None = None
    superseded_at: AwareDatetime | None = None
    park_token: str
    parked_at: AwareDatetime
    session_id: str
    blocker_digest: str
    head_sha: str
    pr_url: str
    worktree: str
    actor: str
    applied_at: AwareDatetime
    from_stage: Stage
    to_stage: Stage
    park_extra_files: list[str] | None
    restored_parked_at: AwareDatetime | None = None
    event_recorded_at: AwareDatetime | None = None
    unverified_since: AwareDatetime | None = None
    unverified_reported_at: AwareDatetime | None = None
    unverified_boundary: UnverifiedBoundary | None = None
    replaced: ReplacedAuthority | None = None
    archived: list[ArchivedArtifact] | None = None
    proof: ScopeRetryProof | None = None


def blocker_digest(reason: str, details: str | None) -> str:
    """Return the sha256 hex digest of one recorded blocker."""
    encoded = json.dumps([reason, details], separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def awaits_plan_signature(task: TicketTask) -> bool:
    """Whether the row holds a returned plan nobody has signed."""
    return task.plan_hold is not None and task.plan_hold.signed_at is None


def holds_reviewed_plan(task: TicketTask) -> bool:
    """Whether the row's current session left a reviewed plan awaiting signature."""
    hold = task.plan_hold
    return (
        hold is not None
        and hold.signed_at is None
        and hold.reviewed_session_id is not None
        and hold.reviewed_session_id == task.session_id
    )


def _is_open_retry(receipt: ScopeRecoveryReceipt) -> bool:
    return receipt.action == _RETRY_ACTION and receipt.state == "pending"


def open_retry(task: TicketTask) -> ScopeRecoveryReceipt | None:
    """Return the latest retry receipt whose authority is still open."""
    return next((r for r in reversed(task.scope_recoveries) if _is_open_retry(r)), None)


def impl_retry(task: TicketTask) -> ScopeRecoveryReceipt | None:
    """Return the open retry the row's IMPL stage runs under, if any."""
    return open_retry(task) if task.stage == Stage.IMPL else None


def restored_park(task: TicketTask) -> ScopeRecoveryReceipt | None:
    """Return the receipt whose invalidation restored the row's current park.

    Only the latest receipt counts, it must belong to this row, and the park it
    restored must still be the row's one (``completed_at``).
    """
    if not task.scope_recoveries:
        return None
    latest = task.scope_recoveries[-1]
    restored = (
        latest.action == _RETRY_ACTION
        and latest.state == "invalidated"
        and latest.row_created_at == task.created_at
        and latest.restored_parked_at is not None
        and latest.restored_parked_at == task.completed_at
    )
    return latest if restored else None


def clear_unverified_streak(receipt: ScopeRecoveryReceipt) -> None:
    """End the receipt's unverified streak, nulling all three fields."""
    receipt.unverified_since = None
    receipt.unverified_reported_at = None
    receipt.unverified_boundary = None


def _invalidate(receipt: ScopeRecoveryReceipt, reason: str) -> None:
    receipt.state = "invalidated"
    receipt.closed_reason = reason
    clear_unverified_streak(receipt)


def settle_open_retry(task: TicketTask) -> None:
    """Close the open retry, if any, as having served its purpose."""
    receipt = open_retry(task)
    if receipt is None:
        return
    receipt.state = "settled"
    clear_unverified_streak(receipt)


def invalidate_open_retry(task: TicketTask, reason: str) -> ScopeRecoveryReceipt | None:
    """Close the open retry as invalidated; return it, or ``None`` if none."""
    receipt = open_retry(task)
    if receipt is not None:
        _invalidate(receipt, reason)
    return receipt


def supersede_receipts(task: TicketTask, reason: str, now: datetime) -> None:
    """Mark every not yet superseded receipt as replaced by a later episode.

    An open retry is also invalidated with *reason*. A settled or already
    invalidated receipt keeps its state and reason, and a replan keeps its
    state so a pending archive can still finish.
    """
    for receipt in task.scope_recoveries:
        if receipt.superseded_at is not None:
            continue
        receipt.superseded_at = now
        if _is_open_retry(receipt):
            _invalidate(receipt, reason)
            _log.info(
                "scope retry invalidated: ticket=%s client=%s reason=%s",
                task.ticket_id,
                task.client,
                reason,
            )
