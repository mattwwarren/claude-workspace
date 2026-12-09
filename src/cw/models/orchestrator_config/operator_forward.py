"""Operator-attention forward-set for the cw-operator SSE channel (RFC 0008 W3).

``OperatorChannelForward`` and its default event-type and task-transition
status sets. Depends on ``cw.models.enums`` only.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from cw.models.enums import (
    WATCHED_TYPES,
    LivenessBucket,
    OrchestratorEventType,
    QueueItemStatus,
)

# RFC 0008 W3 (#1002) default operator-attention forward-set: every type the
# attention watch pages on (WATCHED_TYPES, #3976) plus the channel-only types
# below. task.transition is admitted only for the terminal/attention-worthy
# statuses below (narrowed further by cw.cw_operator_events._admits), and
# session.liveness_changed only at or above liveness_min_bucket; every other
# type is unconditional once present in event_types.
#
# Watched members, defined in cw.models.enums.WATCHED_TYPES: the
# SESSION_NEEDS_ATTENTION and SESSION_LIVENESS_CHANGED pages, and
# OPERATOR_ESCALATION (RFC 0008 capstone, #1015 Q3: the durable escalation
# latch's operator-facing signal), plus the four session types #3976 added.
_CHANNEL_ONLY_EVENT_TYPES: frozenset[OrchestratorEventType] = frozenset(
    {
        OrchestratorEventType.TASK_TRANSITION,
        OrchestratorEventType.TASK_DELETED,
        OrchestratorEventType.PR_REGISTERED,
        OrchestratorEventType.PR_CI_FAILED,
        OrchestratorEventType.PR_REVIEW_RECEIVED,
        OrchestratorEventType.PR_MERGEABLE,
        OrchestratorEventType.PR_MERGED,
        # CONCIERGE_RECOVERED is deliberately EXCLUDED here: it is an
        # audit-trail record of a *mechanical* (non-destructive) recovery the
        # operator does not need paged for, recorded via record_event but
        # never added to this forward-set.
        # GATE_AUTO_APPROVED is deliberately EXCLUDED (since v1.63.0), like
        # CONCIERGE_RECOVERED above: the gate recipes are on by default and
        # release Large gates whose only "reason" was size, so forwarding each
        # release would page the operator for the very noise the recipes
        # remove. It stays in the event log and the ticket's audit comment.
        # Forwarded alongside TICKET_APPROVED: without this correction, a
        # failed queue write/rollback could leave an approval event standing
        # alone as a false-positive operator signal (#2337).
        OrchestratorEventType.TICKET_APPROVAL_FAILED,
        # A failed act-phase mutation leaves the row parked with its page
        # suppressed (dispatch Rule 1 skips SESSION_NEEDS_ATTENTION for a park
        # a recipe will release), so this correction is how the operator
        # learns a person is needed after all.
        OrchestratorEventType.GATE_AUTO_APPROVE_FAILED,
        # RFC 0011 A3 (#1160): an A3 force hold declining the automatic
        # mutation leaves the row parked for a person, same as a failure.
        # Declined rather than raised, but the operator needs to know either
        # way.
        OrchestratorEventType.GATE_AUTO_APPROVE_HELD,
        # RFC 0010 P2 (#1097): a review recipe dispatching an /address-review
        # action with no human in the loop is operator-attention-worthy —
        # forwarded by default (contrast CONCIERGE_RECOVERED, excluded above as
        # audit-only). PR_ACTION_FAILED forwards alongside so a failed dispatch
        # never leaves PR_ACTION_TAKEN standing alone as an uncorrected signal.
        OrchestratorEventType.PR_ACTION_TAKEN,
        OrchestratorEventType.PR_ACTION_FAILED,
        # GitHub #1437: the ssh_key_gate operator escape hatch suppressing an
        # already-live safety probe is attention-worthy.
        OrchestratorEventType.SSH_KEY_GATE_BYPASSED,
        # GitHub #1887: the disk_pressure_gate operator escape hatch
        # suppressing an already-live safety probe is attention-worthy, same
        # rationale as SSH_KEY_GATE_BYPASSED directly above.
        OrchestratorEventType.DISK_PRESSURE_GATE_BYPASSED,
        # GitHub #1730: a review-stage requeue proceeding with no operator-visible
        # confirmation that the send-back comment actually reached the reviewer is
        # a no-human-in-the-loop decision -- operator-attention-worthy, forwarded
        # by default (contrast CONCIERGE_RECOVERED, excluded as audit-only).
        # No companion "delivery succeeded" event exists to pair this with
        # (see #1730 Decisions item 4) -- this event is self-contained, not a
        # correction to another forwarded signal.
        OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        # GitHub #3055 (RFC 0018 S3), narrowed by RFC 0019 O3 (#3707): a codex
        # comment that was not enqueued at all (the durable copy is the only
        # record) -- the operator must be told. REVIEW_VERDICT_COMMENT_UNVERIFIED
        # left this set at O3: no producer emits it any more.
        OrchestratorEventType.REVIEW_VERDICT_COMMENT_SKIPPED,
        # RFC 0019 T2 (#3712): a comment id reported with a contradicting
        # author_id is untrusted from now on -- the operator must be told.
        # REVIEW_OPERATOR_CONTEXT_UNDELIVERED left this set at T2 (no producer).
        # TICKET_SNAPSHOT_DEGRADED is deliberately EXCLUDED: per-pass noise.
        OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT,
        # GitHub #3706 (RFC 0019 O2): an outbox post that may be public but is
        # unconfirmed, one the store gave up on (unreadable body), and one
        # returned to pending (binding unreachable, or held after a per-entry
        # failure until `cw outbox drain --force`) each need the operator.
        # OUTBOX_ENTRY_DELIVERED is deliberately EXCLUDED: an audit record only
        # (contrast REVIEW_VERDICT_COMMENT_POSTED, excluded the same way).
        OrchestratorEventType.OUTBOX_ENTRY_UNVERIFIED,
        OrchestratorEventType.OUTBOX_ENTRY_SKIPPED,
        OrchestratorEventType.OUTBOX_ENTRY_PENDING,
    }
)
_DEFAULT_OPERATOR_EVENT_TYPES: frozenset[OrchestratorEventType] = (
    _CHANNEL_ONLY_EVENT_TYPES | WATCHED_TYPES
)
_DEFAULT_OPERATOR_TASK_TRANSITION_STATUSES: frozenset[QueueItemStatus] = frozenset(
    {
        QueueItemStatus.BLOCKED_ON_USER,
        QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        QueueItemStatus.COMPLETED,
        QueueItemStatus.FAILED,
        QueueItemStatus.CANCELLED,
    }
)


class OperatorChannelForward(BaseModel):
    """Declarative forward-set for the cw-operator SSE channel (RFC 0008 W3).

    Consumed by ``cw.cw_operator_events``'s filter engine, which additionally
    applies the two sub-condition rules referenced above (task.transition's
    ``new_status`` and session.liveness_changed's ``new_bucket`` are compared
    against ``task_transition_statuses``/``liveness_min_bucket`` respectively;
    every other admitted type in ``event_types`` forwards unconditionally).
    No coercion validator by design -- see the field docstring on
    ``OrchestratorConfig.operator_channel_forward``. See GitHub #1002.
    """

    model_config = ConfigDict(extra="forbid")

    event_types: frozenset[OrchestratorEventType] = Field(
        default_factory=lambda: frozenset(_DEFAULT_OPERATOR_EVENT_TYPES)
    )
    task_transition_statuses: frozenset[QueueItemStatus] = Field(
        default_factory=lambda: frozenset(_DEFAULT_OPERATOR_TASK_TRANSITION_STATUSES)
    )
    # The lowest bucket of cw.attention_watch.SURFACED_LIVENESS, so the
    # default floor pages exactly where the watch does (pinned by a test,
    # #3976). Kept configurable: a lower floor still forwards.
    liveness_min_bucket: LivenessBucket = LivenessBucket.STALE_30M
