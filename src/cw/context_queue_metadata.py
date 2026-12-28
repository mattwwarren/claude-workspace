"""The ``queue_metadata`` block of a worker's ``.claude/cw-context.json``.

Extracted from ``cw.spawn`` (#2702) so the block can grow without pushing that
module past the size ceiling. The schema history of each key lives beside
``cw.context_schema.CW_CONTEXT_SCHEMA_VERSION``. Imports only the stdlib and
``cw.models``, so it carries no import-cycle risk. Also owns the
``operator_resolutions_source`` identity (#2728) computed from the list and
serializes the bounded ``review_feedback`` payload and the v20
``review_attestation`` (#3040) on every spawn. It stays a pure row
serializer: the attestation is copied as stored, never re-sorted or checked
against HEAD (``cw review attestation check`` does that).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import TYPE_CHECKING

from cw.models import (
    MUST_FIX_OVERRIDE_KEY,
    PLAN_APPROVED_FINGERPRINT_KEY,
    SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY,
    SCOPE_DRIFT_APPROVED_HEAD_KEY,
)
from cw.models.gate_release import GATE_RELEASES_KEY
from cw.models.operator_resolution import OPERATOR_RESOLUTIONS_KEY
from cw.models.review_attestation import REVIEW_ATTESTATION_KEY
from cw.models.review_feedback import REVIEW_FEEDBACK_KEY
from cw.models.scope_recovery import awaits_plan_signature, impl_retry
from cw.posted_comments import claim_hold, claimed_ids

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import TicketTask
    from cw.models.operator_resolution import OperatorResolution

OPERATOR_RESOLUTIONS_SOURCE_KEY = "operator_resolutions_source"
"""The ``queue_metadata`` wire key carrying the list's ``row:<N>:<sha>`` identity."""
REVIEW_APPROVAL_KEY = "review_approval"
"""The ``queue_metadata`` wire key carrying the row's review approval (#2767)."""
BRANCH_KEY = "branch"
# Derived at spawn (#3694), not by build_queue_metadata: the REVIEW verdict's
# MUST_FIX findings for a regress into IMPL, or null. It reads the worktree, so
# the pure serializer never sets it; cw.stage_verification.impl_regress_findings
# owns the value.
REGRESS_REVIEW_FINDINGS_KEY = "regress_review_findings"
# Derived at spawn (#3761), not by build_queue_metadata: the row's resolutions
# and operator constraints as one bounded oldest-first stream for an IMPL run,
# or null. It needs stage gating, redaction and a byte cap, so the pure
# serializer never sets it; cw.stage_verification.impl_operator_directions owns
# the value.
OPERATOR_DIRECTIONS_KEY = "operator_directions"
# Derived at spawn (#4145), not by build_queue_metadata: for an IMPL row whose
# branch conflicts with origin/<base>, the base, its probed sha and the
# conflicted files, or null. It runs a live merge probe against the worktree,
# so the pure serializer never sets it;
# cw.stage_verification.impl_merge_conflict owns the value.
MERGE_CONFLICT_KEY = "merge_conflict"
# Derived at spawn (#4255), not by build_queue_metadata: for an IMPL or REVIEW
# row, the plan findings still open on the ticket as `{text, count}`, or null
# (no ledger, nothing open, or another stage), or `{error: <reason>}` when the
# ledger could not be read. It reads the ledger store, so the pure serializer
# never sets it; cw.plan_ledger owns the value.
PLAN_OBLIGATIONS_KEY = "plan_obligations"
# #4598: the comment ids sessions of this ticket reported posting. A comment
# named here grants nothing; it still counts as an objection or a constraint.
POSTED_COMMENT_IDS_KEY = "posted_comment_ids"
# #4598: true while one of those ids cannot be matched to a comment yet, so on
# GitHub no comment grants anything. Both keys are absent when they say nothing.
POSTED_COMMENT_HOLD_KEY = "posted_comment_hold"
# Top-level (not queue_metadata) key the worker reads for the branch its work
# merges into (RFC 0020 A1, #3781). Always a non-empty string; see
# context_base_branch. It stays out of build_queue_metadata for that reason.
BASE_BRANCH_KEY = "base_branch"
"""The ``queue_metadata`` wire key carrying the row's recorded branch (#2948)."""

PLAN_RETURN_KEY = "plan_return"
"""The ``queue_metadata`` wire key describing a returned plan (#4042)."""
SCOPE_RETRY_KEY = "scope_retry"
"""The ``queue_metadata`` wire key binding an open scope drift retry (#4042)."""

_ROW_SOURCE_PREFIX = "row"
_ROW_SOURCE_SEPARATOR = ":"
_JSON_COMPACT_SEPARATORS = (",", ":")
_DIGEST_ENCODING = "ascii"


def context_base_branch(base_branch: str | None, default_branch: str) -> str:
    """The top-level ``base_branch`` value a worker's context carries (#3781).

    The row's recorded base when it has one, else the client's default branch,
    so the stamped value is always a non-empty string.
    """
    return base_branch or default_branch


_WORLD_STATE_KEY = "world_state_snapshot"
_ORIGIN_MAIN_KEY = "origin_main_branch"


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def base_branch_from_context(context: Mapping[str, object] | None) -> str | None:
    """The branch a worker's context says its work merges into (RFC 0020 S3a).

    Reads the top-level ``base_branch`` (v23, #3781). A v22 context lacks it, so
    the read falls back to ``world_state_snapshot.origin_main_branch``, which
    the same spawn wrote from the client's default branch. ``None`` when neither
    names a non-empty string. The one reader of this key outside the spawn writer.
    """
    if context is None:
        return None
    base = _non_empty_str(context.get(BASE_BRANCH_KEY))
    if base is not None:
        return base
    snapshot = context.get(_WORLD_STATE_KEY)
    if not isinstance(snapshot, Mapping):
        return None
    return _non_empty_str(snapshot.get(_ORIGIN_MAIN_KEY))


def operator_resolutions_source(
    resolutions: Sequence[OperatorResolution],
) -> str | None:
    """The content-bound identity ``row:<N>:<sha256>`` of a row's resolutions (#2728).

    ``N`` is the highest ``round``; the digest covers every entry text in round
    order, so a re-enqueued row whose earlier rounds differ never reuses a
    surviving draft's identity. ``None`` for an empty list.

    The digest input is the compact JSON array of the texts with the default
    ``ensure_ascii``: pure ASCII bytes, unambiguous across entry boundaries,
    and a lone surrogate cannot raise at encode time.
    """
    if not resolutions:
        return None
    ordered = sorted(resolutions, key=lambda resolution: resolution.round)
    payload = json.dumps(
        [resolution.text for resolution in ordered],
        separators=_JSON_COMPACT_SEPARATORS,
    ).encode(_DIGEST_ENCODING)
    digest = hashlib.sha256(payload).hexdigest()
    return _ROW_SOURCE_SEPARATOR.join(
        (_ROW_SOURCE_PREFIX, str(ordered[-1].round), digest)
    )


def build_queue_metadata(task: TicketTask) -> dict[str, object]:
    """The ``queue_metadata`` dict cw threads from *task*'s row to its worker."""
    return {
        # v28 (#4598): present only when a session of the ticket reported a post.
        **_posted_comment_keys(task),
        "scope_hint": task.scope_hint,
        "plan_source": task.plan_source,
        "headless_timeout_override": task.headless_timeout_override,
        # #1794: Stage is a StrEnum, so json.dumps renders this as the plain
        # stage value (or null) with no .value call.
        "regressed_into_stage": task.regressed_into_stage,
        # #1730: sibling per-arrival marker -- true means this re-entry may
        # carry an operator send-back the review stage must treat as a binding
        # adjudication input.
        "pending_operator_comment": task.pending_operator_comment,
        # v7: tracker-neutral plan-approval evidence for the plan stage's
        # Checkpoint 1 (Large-scope carve-out).
        "plan_approved_at": (
            task.plan_approved_at.isoformat()
            if task.plan_approved_at is not None
            else None
        ),
        # v8 (#2102): the draft the approval above was bound to. Checkpoint 1
        # requires it to equal the resumed draft's own fingerprint before the
        # approval counts as evidence.
        PLAN_APPROVED_FINGERPRINT_KEY: task.plan_approved_fingerprint,
        # v9 (#2337): the operator's plan_scope_drift grant and the branch head
        # it is bound to, read by Step 2.5 gate 2.
        SCOPE_DRIFT_APPROVED_EXTRA_FILES_KEY: task.scope_drift_approved_extra_files,
        SCOPE_DRIFT_APPROVED_HEAD_KEY: task.scope_drift_approved_head,
        # v10 (#2205): the operator's MUST_FIX override, read by FINALIZE's
        # check_must_fix_override.py.
        MUST_FIX_OVERRIDE_KEY: (
            task.must_fix_override.model_dump(mode="json")
            if task.must_fix_override is not None
            else None
        ),
        # v12 (#2702): the row's `cw dev-queue resolve` entries, always a full
        # list in round order ([] when empty), read by auto-dev-plan.md Step 1b
        # as binding resolutions.
        # Why: delivered whole on every spawn so binding content is never dropped.
        # The list is bounded at record time instead: `cw dev-queue resolve`
        # refuses an append past MAX_TOTAL_RESOLUTION_BYTES (#2727); a row grown
        # before that cap is still delivered whole.
        OPERATOR_RESOLUTIONS_KEY: [
            # cw's own attribution fact, not worker input (#4506).
            resolution.model_dump(mode="json", exclude={"parked_session_id"})
            for resolution in task.operator_resolutions
        ],
        # v13 (#2728): `row:<N>:<sha256>` over the whole list, computed here so
        # the worker never hashes; null when the list is empty.
        OPERATOR_RESOLUTIONS_SOURCE_KEY: operator_resolutions_source(
            task.operator_resolutions
        ),
        # v14 (#2767): the row's REVIEW-stage approval record, read by
        # auto-dev-finalize.md Step 4.0 before a large ticket ships.
        REVIEW_APPROVAL_KEY: _review_approval(task),
        # v17 (#2948): the row's recorded branch, null for a normal row. The
        # stage docs' "Branch resolution" paragraph defines <branch-name> from
        # it, falling back to <branch-prefix>/<ticket-id> when null.
        BRANCH_KEY: task.branch,
        # v18: bounded review evidence for the exact PR head under review. Keep
        # the key present on every spawn; a row without feedback carries null.
        REVIEW_FEEDBACK_KEY: (
            task.review_feedback.model_dump(mode="json")
            if task.review_feedback is not None
            else None
        ),
        # v20 (#3040): the row's head-pinned review sign-off attestation, null
        # when none. Always present; serialized as stored (already in wire
        # order), and only a claim to `cw review attestation check`.
        REVIEW_ATTESTATION_KEY: (
            task.review_attestation.model_dump(mode="json")
            if task.review_attestation is not None
            else None
        ),
        # v25 (#4042): set while a returned plan waits for its signature.
        PLAN_RETURN_KEY: _plan_return(task),
        # v25 (#4042): set only for an open scope drift retry at IMPL; the
        # worker rechecks head and base against it before its first write.
        SCOPE_RETRY_KEY: _scope_retry(task),
        # v29 (#4605): every gate a gate recipe released on this row, oldest
        # first ([] when none). The worker names its stage's release in its own
        # ticket comment; nothing is decided from it.
        GATE_RELEASES_KEY: [
            release.model_dump(mode="json") for release in task.gate_releases
        ],
    }


def _posted_comment_keys(task: TicketTask) -> dict[str, object]:
    """The claims that restrict a worker's reading of the ticket's comments."""
    keys: dict[str, object] = {}
    if ids := claimed_ids(task):
        keys[POSTED_COMMENT_IDS_KEY] = sorted(ids)
    if claim_hold(task):
        keys[POSTED_COMMENT_HOLD_KEY] = True
    return keys


def _plan_return(task: TicketTask) -> dict[str, object] | None:
    """The returned plan a pending signature hold describes, or None.

    ``historical_review_feedback`` is the record the replan removed, delivered
    only while the head it reviewed is still the adopted head. It is never the
    row's ``review_feedback``.
    """
    hold = task.plan_hold
    if hold is None or not awaits_plan_signature(task):
        return None
    receipt = next(
        (r for r in task.scope_recoveries if r.transition_id == hold.transition_id),
        None,
    )
    if receipt is None:
        return None
    feedback = None if receipt.replaced is None else receipt.replaced.review_feedback
    if feedback is not None and feedback.reviewed_sha.lower() != task.adopted_head_sha:
        feedback = None
    return {
        "transition_id": hold.transition_id,
        "returned_at": hold.applied_at.isoformat(),
        "head_sha": receipt.head_sha,
        "park_extra_files": receipt.park_extra_files,
        "historical_review_feedback": (
            None if feedback is None else feedback.model_dump(mode="json")
        ),
    }


def _scope_retry(task: TicketTask) -> dict[str, str] | None:
    """The head and bases the open IMPL retry is bound to, or None."""
    receipt = impl_retry(task)
    if receipt is None or receipt.proof is None:
        return None
    return {
        "transition_id": receipt.transition_id,
        "head_sha": receipt.head_sha,
        "base_branch": receipt.proof.base_branch,
        "bound_base_oid": receipt.proof.bound_base_oid,
        "proof_base_oid": receipt.proof.proof_base_oid,
    }


def _review_approval(task: TicketTask) -> dict[str, str | None] | None:
    """``{approved_at, approver_kind, reviewed_sha}``, or None when unstamped.

    ``reviewed_sha`` stays None when the review sentinel carried no head;
    Step 4.0 parks on that rather than treating it as a match.
    """
    if task.review_approved_at is None:
        return None
    return {
        "approved_at": task.review_approved_at.isoformat(),
        "approver_kind": task.review_approver_kind,
        "reviewed_sha": task.review_approved_sha,
    }
