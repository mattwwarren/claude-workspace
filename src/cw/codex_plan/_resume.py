"""The codex PLAN resumed-round contract, run by cw (#3464, RFC 0018 C1).

cw, not the read-only model, owns every mechanical rule of a resumed round:
the resolutions delta (and its one-shot revision), the approved-fingerprint
fast path, the round counter and its cap, and the fingerprint settle. The
round's bookkeeping lives in one :class:`RoundBook`, which every draft write
renders, so the leading block is always in grammar order.

Revocation needs positive evidence (R8): a new row source, or a different
marker source while the applied comment or body source is itself still
observed. An applied comment or body source the snapshot merely does not
show (deleted, unbound, partial or unavailable snapshot) never revokes: the
round parks for the operator, blocked ``agent_block`` and retry-eligible,
with the approval standing and the draft untouched.

A comment a session reported posting grants nothing (#4598). When the applied
comment source is claimed afterwards and no other source is current, the approval
is revoked and no revision runs. While an unresolved claim holds the ticket's
comment grants, an unclaimed applied source is kept, and a newer marker comment
parks the round retry-eligible with the approval standing.

The codex fast path takes an approved draft with no turn, and only on fingerprint
equality with the row approval (#4654). A resolutions comment newer than that
approval is no delta: it revises and revokes nothing, and a friction line asks for
a row entry. No other ticket comment is compared with the approval.

A requeue of an unanswered decision park (no newer resolution, no unapplied
source, no tracker delta) re-emits that park before any of this (#4256). An
applied comment source that only the hold hides is not unapplied (#4598).

Off GitHub this module reads a stored snapshot that may be stale, and only a turn
refreshes it (#4601). There nothing that rests on the snapshot ends the round
before the turn: no decision park is re-emitted, and an unobserved applied source
or a held newer marker is judged after the turn (:func:`source_park`), with the
approval standing and the pre-turn draft back in place. A decision park nothing
answered then keeps its number (:func:`cw.codex_plan._decisions.standing_park`).
"""

from __future__ import annotations

import dataclasses
import functools
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from cw.auto_dev_result import AutoDevResult, Health
from cw.auto_dev_result.schema._vocab import AGENT_BLOCK_BLOCKER_REASON
from cw.codex_plan._decisions import (
    applied_source_claimed,
    hardening_newer_than_approval,
    reemit_unanswered,
)
from cw.codex_plan._draft_store import pre_turn_draft_path
from cw.codex_plan._exits import _Exit, _with_friction
from cw.codex_plan._post import ASSOCIATION_UNKNOWN_HINT
from cw.codex_plan._result import (
    PLAN_AMBIGUITIES_PENDING,
    PLAN_PREMISES_PENDING,
    STAGE_PLAN_GENERATED,
    draft_fingerprint_on_disk,
    stamp_plan_result,
    write_plan_draft,
)
from cw.codex_plan._revise import revise_plan
from cw.codex_plan._text_turn import refusal_block
from cw.codex_plan._tracker import (
    BODY_SOURCE_PREFIX,
    COMMENT_SOURCE_PREFIX,
    ROW_SOURCE_PREFIX,
    SOURCE_NONE,
    join_resolutions,
    source_observed,
    unbound_line,
)
from cw.codex_plan._turn_io import TrackerState, tracker_state
from cw.dev_queue.approval import revoke_plan_approval
from cw.exceptions import CwError
from cw.plan_files import (
    parse_plan_files_modified,
    parse_plan_lines_estimate,
    parse_plan_scope_tier,
)
from cw.plan_fingerprint import (
    ATTEMPT_FAILED,
    ATTEMPT_STARTED,
    ATTEMPT_SUCCEEDED,
    ApprovalRevoked,
    LeadingBlock,
    ResolutionsAttempt,
    compute_plan_draft_fingerprint,
    is_plan_draft_fingerprint,
)
from cw.posted_comments import claimed_ids, unresolved_claims
from cw.stage_verification.plan_gates import PLAN_STAGE_COMPLETE, has_approval_evidence
from cw.ticket_snapshot import BindReason

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.codex_plan._result import ResumeDraft
    from cw.codex_plan._run import _McpTarget, _Run
    from cw.codex_plan._text_turn import RevisionOutcome
    from cw.codex_plan._tracker import TrackerObservation
    from cw.codex_plan._turn_io import DraftTurn
    from cw.models import TicketTask

#: The round cap: a park at N >= ROUND_CAP blocks instead of re-parking.
ROUND_CAP: Final = 2
#: How long a ``started`` attempt reserves its source identity.
ATTEMPT_LEASE: Final = timedelta(minutes=15)
#: The ``reason`` of the fast path's ``s1_ambiguity_scan_skipped`` event.
APPROVED_FINGERPRINT_MATCH: Final = "approved_fingerprint_match"
NO_APPROVAL_EVIDENCE: Final = "no_approval_evidence"
APPROVED_FINGERPRINT_MISMATCH: Final = "approved_fingerprint_mismatch"
NO_SCOPE_TIER: Final = "no_scope_tier"
#: The revoke's audit labels (R13): the codex source, and the delta reason.
REVOKE_SOURCE: Final = "codex_plan_resume"
REVOKE_REASON: Final = "preflight_resolutions_delta"
UNOBSERVED_FRICTION_PREFIX: Final = "resolutions-source-unobserved: "
HELD_FRICTION_PREFIX: Final = "posted-comment-id-unresolved: "
_UTC_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"
#: The Step 4c EXIT park statuses: the round counter counts only these.
EXIT_STATUSES: Final = frozenset({PLAN_AMBIGUITIES_PENDING, PLAN_PREMISES_PENDING})


@dataclass
class RoundBook:
    """The round's mutable bookkeeping state; every draft write renders it."""

    block: LeadingBlock = dataclasses.field(default_factory=LeadingBlock)

    def update(self, **changes: Any) -> None:
        self.block = dataclasses.replace(self.block, **changes)


@dataclass(frozen=True)
class GateOutcome:
    """The round after the gate: its run, the draft body, and what follows."""

    run: _Run
    body: str
    reason: str
    row_delta: bool = False

    @property
    def fast_path(self) -> bool:
        return self.reason == APPROVED_FINGERPRINT_MATCH


def _now() -> str:
    return datetime.now(UTC).strftime(_UTC_FORMAT)


def _is_channel_source(source: str | None) -> bool:
    return source is not None and source.startswith(
        (COMMENT_SOURCE_PREFIX, BODY_SOURCE_PREFIX)
    )


def fast_path_reason(task: TicketTask, body: str) -> str:
    """Why *body* does or does not take the fast path (fingerprint equality)."""
    if not has_approval_evidence(task):
        return NO_APPROVAL_EVIDENCE
    if task.plan_approved_fingerprint != compute_plan_draft_fingerprint(body):
        return APPROVED_FINGERPRINT_MISMATCH
    if parse_plan_scope_tier(body) is None:
        return NO_SCOPE_TIER
    return APPROVED_FINGERPRINT_MATCH


def synthesize_fast_path_result(run: _Run, body: str) -> AutoDevResult:
    """The fast path's sentinel, from the approved draft itself (no turn ran)."""
    health = Health(
        lowest_agent_confidence=None,
        any_incomplete_risk=False,
        recommendation="PROCEED",
    )
    payload: dict[str, Any] = {
        "status": PLAN_STAGE_COMPLETE,
        "plan_source": "generated",
        "scope": {
            "tier": parse_plan_scope_tier(body),
            "files": len(parse_plan_files_modified(body)),
            "lines_estimate": parse_plan_lines_estimate(body),
            "forbidden_touched": False,
        },
        "health": health.model_dump(mode="json"),
        "friction_highlights": [],
        "ambiguities": [],
        "premises": [],
        "blocker": None,
        "prior_pr_warnings": [],
        "next_actions": [],
    }
    return stamp_plan_result(
        payload, ticket_id=run.task.ticket_id, worktree=run.worktree
    )


def _checkpoint(run: _Run, body: str) -> _Exit | None:
    """Write the draft with the book; a fail-closed block when it cannot."""
    try:
        write_plan_draft(run.worktree, body, book=run.book.block)
    except OSError as exc:
        return run.blocked(
            STAGE_PLAN_GENERATED,
            AGENT_BLOCK_BLOCKER_REASON,
            f"the resolutions bookkeeping could not be written ({type(exc).__name__})",
        )
    return None


def _revoke_approval(run: _Run) -> _Run | _Exit:
    """Revoke the row approval durably (fail closed); the run with a cleared task."""
    try:
        outcome = revoke_plan_approval(
            run.task.ticket_id,
            client_name=run.task.client,
            resolutions_source=REVOKE_SOURCE,
            reason=REVOKE_REASON,
            bounded=True,
        )
    except (CwError, OSError) as exc:
        return run.blocked(
            STAGE_PLAN_GENERATED,
            AGENT_BLOCK_BLOCKER_REASON,
            f"the plan approval could not be revoked ({type(exc).__name__}); "
            "the resolutions delta was not applied",
        )
    previous = outcome.get("previous_fingerprint")
    cleared_any = bool(outcome.get("cleared"))
    if (
        cleared_any
        and isinstance(previous, str)
        and is_plan_draft_fingerprint(previous)
    ):
        run.book.update(revoked=ApprovalRevoked(at=_now(), fingerprint=previous))
    cleared = run.task.model_copy(
        update={"plan_approved_at": None, "plan_approved_fingerprint": None}
    )
    return dataclasses.replace(run, task=cleared)


def _lease_active(attempt: ResolutionsAttempt) -> bool:
    """A lease still in the future; an unparsable one counts as expired."""
    try:
        until = datetime.strptime(attempt.lease_until or "", _UTC_FORMAT).replace(
            tzinfo=UTC
        )
    except ValueError:
        return False
    return until > datetime.now(UTC)


def _reserve(run: _Run, source: str, body: str) -> _Exit | None:
    """Take the 15-minute lease for *source*, or block on a live or used one."""
    attempt = run.book.block.attempted
    if attempt is not None and attempt.source == source:
        if attempt.outcome != ATTEMPT_STARTED:
            return run.blocked(
                STAGE_PLAN_GENERATED,
                AGENT_BLOCK_BLOCKER_REASON,
                f"the one resolutions revision for {source} was already used "
                f"(outcome={attempt.outcome}); record a new resolution to retry",
            )
        if _lease_active(attempt):
            return run.blocked(
                STAGE_PLAN_GENERATED,
                AGENT_BLOCK_BLOCKER_REASON,
                f"an active reservation holds {source} until {attempt.lease_until}",
            )
    lease_until = (datetime.now(UTC) + ATTEMPT_LEASE).strftime(_UTC_FORMAT)
    run.book.update(
        attempted=ResolutionsAttempt(
            source=source, outcome=ATTEMPT_STARTED, lease_until=lease_until
        )
    )
    return _checkpoint(run, body)


def _revise_for_resolutions(
    run: _Run, target: _McpTarget, body: str, source: str
) -> str | _Exit:
    """The lease, then the one revision turn; the revised body or an exit."""
    prior = run.book.block.attempted
    reserved = _reserve(run, source, body)
    if reserved is not None:
        return reserved
    outcome = revise_plan(
        run,
        target,
        body=body,
        resolutions=join_resolutions(run.task.operator_resolutions, run.hardening),
    )
    if outcome.text is not None:
        return outcome.text
    if run.posts.unrestored:
        # No checkpoint: the record's restore would undo it at the next dispatch,
        # and the draft on disk has no backup.
        return _unrestored_block(run, "the resolutions revision gave no plan")
    if outcome.backend_refusal or outcome.exit is not None:
        run.book.update(attempted=prior)
        return _checkpoint(run, body) or _released_exit(run, outcome)
    return _failed_revision(run, body, source, outcome.reason)


def _released_exit(run: _Run, outcome: RevisionOutcome) -> _Exit:
    """The turn's own exit, or the backend refusal, once the lease is released."""
    if outcome.exit is not None:
        return outcome.exit
    reason, details = refusal_block(
        outcome,
        "the resolutions revision",
        suffix="; the reservation was released",
    )
    return run.blocked(STAGE_PLAN_GENERATED, reason, details, retry_eligible=True)


def _failed_revision(run: _Run, body: str, source: str, why: str) -> _Exit:
    """A failed revision consumes the attempt, revokes, and blocks."""
    revoked = _revoke_approval(run)
    if isinstance(revoked, _Exit):
        return revoked
    revoked.book.update(attempted=ResolutionsAttempt(source, ATTEMPT_FAILED))
    written = _checkpoint(revoked, body)
    return written or revoked.blocked(
        STAGE_PLAN_GENERATED,
        AGENT_BLOCK_BLOCKER_REASON,
        f"the resolutions revision for {source} failed: {why}; the prior draft "
        "is kept and this source is not retried",
    )


def _applied(run: _Run, revised: str, source: str, **book: Any) -> _Exit | None:
    """Record the applied source, then checkpoint the revised draft with it.

    ``succeeded`` is recorded only once the valid revised draft is on disk, in
    the same write as the ``applied`` source (and any *book* changes such as the
    round reset), so a later turn exit cannot strand the revision behind a
    ``started`` lease. A failed write blocks fail-closed.
    """
    run.book.update(
        attempted=ResolutionsAttempt(source, ATTEMPT_SUCCEEDED),
        applied=source,
        **book,
    )
    return _checkpoint(run, revised)


def _non_row_delta(
    run: _Run, target: _McpTarget, body: str, source: str
) -> GateOutcome | _Exit:
    """Revoke first, then revise, then record the applied source."""
    revoked = _revoke_approval(run)
    if isinstance(revoked, _Exit):
        return revoked
    revised = _revise_for_resolutions(revoked, target, body, source)
    if isinstance(revised, _Exit):
        return revised
    written = _applied(revoked, revised, source)
    if written is not None:
        return written
    return GateOutcome(revoked, revised, fast_path_reason(revoked.task, revised))


def finish_row_delta(run: _Run, revised: str, source: str) -> GateOutcome | _Exit:
    """After a row revision: keep an equal approval, else revoke; reset the round."""
    if fast_path_reason(run.task, revised) == APPROVED_FINGERPRINT_MATCH:
        written = _applied(run, revised, source)
        if written is not None:
            return written
        return GateOutcome(run, revised, APPROVED_FINGERPRINT_MATCH, row_delta=True)
    revoked = _revoke_approval(run)
    if isinstance(revoked, _Exit):
        return revoked
    written = _applied(revoked, revised, source, scan_round=0)
    if written is not None:
        return written
    return GateOutcome(
        revoked, revised, fast_path_reason(revoked.task, revised), row_delta=True
    )


def _row_delta(
    run: _Run, target: _McpTarget, body: str, source: str
) -> GateOutcome | _Exit:
    revised = _revise_for_resolutions(run, target, body, source)
    if isinstance(revised, _Exit):
        return revised
    return finish_row_delta(run, revised, source)


def _unobserved_park(run: _Run, applied: str, observation: TrackerObservation) -> _Exit:
    """The fail-closed park for an applied source this snapshot does not show.

    A source that is there but does not bind names the reason. Only an unknown
    author association (the lookup may have failed) or a source the snapshot
    does not show can be cured by a re-dispatch; any other reason needs a row
    resolution.
    """
    key = (
        "body"
        if applied.startswith(BODY_SOURCE_PREFIX)
        else applied.removeprefix(COMMENT_SOURCE_PREFIX)
    )
    reason = dict(observation.unbound).get(key)
    unknown = reason == BindReason.ASSOCIATION_UNKNOWN
    details_hint = friction_hint = ""
    if unknown:
        label = "body section" if key == "body" else "comment"
        details_hint = f" The {label}: {ASSOCIATION_UNKNOWN_HINT}."
        friction_hint = f"; {ASSOCIATION_UNKNOWN_HINT}"
    if reason is None or unknown:
        finding = (
            "is not shown by this round's ticket snapshot, so cw cannot tell "
            "whether the operator changed it"
        )
        advice = (
            "re-dispatch once the ticket snapshot is readable again, or record a "
            "row resolution with cw dev-queue resolve"
        )
        state = "not shown by this round's snapshot"
    else:
        finding = f"no longer binds (reason={reason})"
        advice = "record a row resolution with cw dev-queue resolve"
        state = "not binding in this round's snapshot"
    exit_ = run.blocked(
        STAGE_PLAN_GENERATED,
        AGENT_BLOCK_BLOCKER_REASON,
        f"the applied resolutions source {applied} {finding}. The plan approval "
        f"stands. To unblock: {advice} (a new row source takes the normal delta "
        f"path).{details_hint}",
        retry_eligible=True,
        plan_draft_fingerprint=draft_fingerprint_on_disk(run.worktree),
    )
    tokens = [
        f"{UNOBSERVED_FRICTION_PREFIX}{applied} {state} "
        f"— approval left standing, parked for the operator{friction_hint}"
    ]
    if reason is not None:
        tokens.append(unbound_line(key, reason))
    return dataclasses.replace(exit_, result=_with_friction(exit_.result, tokens))


def _held_park(run: _Run, newest: str) -> _Exit:
    """The park for a newer marker comment the hold does not let cw apply (#4598)."""
    ids = ", ".join(unresolved_claims(run.task))
    exit_ = run.blocked(
        STAGE_PLAN_GENERATED,
        AGENT_BLOCK_BLOCKER_REASON,
        f"the resolutions comment {newest} cannot be applied yet: a session reported "
        f"posting {ids}, which cw could not match to a comment of this ticket, so "
        "no comment grants anything. The plan approval stands. To unblock: "
        "re-dispatch once the comment lookup succeeds, or record a row resolution "
        "with cw dev-queue resolve.",
        retry_eligible=True,
        plan_draft_fingerprint=draft_fingerprint_on_disk(run.worktree),
    )
    token = (
        f"{HELD_FRICTION_PREFIX}{ids} not matched to a comment; resolutions comment "
        f"{newest} is held, approval left standing"
    )
    return dataclasses.replace(exit_, result=_with_friction(exit_.result, [token]))


def _newer_held_marker(applied: str | None, state: TrackerState) -> str | None:
    """The newest marker comment, when it is not the applied source.

    The markers are read claim-blind: a newer one is a delta cw cannot judge yet.
    """
    markers = state.observation.marker_comment_ids()
    if markers and applied != f"{COMMENT_SOURCE_PREFIX}{markers[-1]}":
        return markers[-1]
    return None


def _held_gate(run: _Run, state: TrackerState) -> _Exit | None:
    """Under the hold, with no claimed applied source: keep it, or park."""
    applied = run.book.block.applied
    newest = _newer_held_marker(applied, state)
    if newest is not None:
        return _held_park(run, newest)
    if applied is None:
        run.book.update(applied=SOURCE_NONE)
    return None


def source_park(run: _Run, state: TrackerState) -> Callable[[], _Exit] | None:
    """The park *state*'s resolutions source calls for, built when called.

    For a non-GitHub round, after its turn: the applied comment or body source
    is still not observed, or the hold covers a newer marker comment. The caller
    builds it through :func:`restored_source_park`, because the park reports the
    fingerprint of the draft on disk.
    """
    applied = run.book.block.applied
    current = state.source.current
    if current is not None and current.startswith(ROW_SOURCE_PREFIX):
        return None
    channel = _is_channel_source(applied)
    if channel and not source_observed(str(applied), state.observation):
        return functools.partial(_unobserved_park, run, str(applied), state.observation)
    claimed = applied_source_claimed(applied, claimed_ids(run.task))
    if current != SOURCE_NONE or not state.observation.held or claimed:
        return None
    newest = _newer_held_marker(applied, state)
    # One that bound before the turn still binds, so the hold is not on it.
    if newest is None or newest in state.observation.granting_marker_comment_ids():
        return None
    return functools.partial(_held_park, run, newest)


def restored_source_park(
    run: _Run, draft: DraftTurn, park: Callable[[], _Exit]
) -> _Exit:
    """*park*, built over the pre-turn draft: it and the approval are about that.

    A draft that cannot be put back blocks instead, naming the record that the
    next dispatch restores it from.
    """
    if draft.restore():
        return park()
    return _unrestored_block(run, "the applied resolutions source calls for a park")


def _unrestored_block(run: _Run, why: str) -> _Exit:
    """The block when a pre-turn draft could not be put back; its record stays."""
    record = pre_turn_draft_path(run.client.name, run.task.ticket_id)
    return run.blocked(
        STAGE_PLAN_GENERATED,
        AGENT_BLOCK_BLOCKER_REASON,
        f"{why}, but the pre-turn draft could not be put back; it is recorded at "
        f"{record} and the next PLAN dispatch restores it",
        retry_eligible=True,
    )


def _revoke_claimed_source(run: _Run, body: str) -> GateOutcome | _Exit:
    """The applied comment turned out to be a session's own: revoke, no revision.

    No attempt is recorded, so the round goes on to its normal turn; the draft
    keeps the text it was revised with, and the lost approval sends it back for
    sign-off.
    """
    revoked = _revoke_approval(run)
    if isinstance(revoked, _Exit):
        return revoked
    revoked.book.update(applied=SOURCE_NONE)
    written = _checkpoint(revoked, body)
    if written is not None:
        return written
    return GateOutcome(revoked, body, fast_path_reason(revoked.task, body))


def _newer_than_approval(task: TicketTask, state: TrackerState, current: str) -> bool:
    """Whether *current* is a comment posted after the plan was approved."""
    return current.removeprefix(COMMENT_SOURCE_PREFIX) in hardening_newer_than_approval(
        task, state.observation
    )


def _channel_gate(
    run: _Run, target: _McpTarget, body: str, state: TrackerState, current: str
) -> GateOutcome | _Exit | None:
    """A non-row current source against the applied one; ``None``: no delta.

    Off GitHub the two parks wait for the turn (:func:`source_park`).
    """
    applied = run.book.block.applied
    channel = _is_channel_source(applied)
    if channel and not source_observed(str(applied), state.observation):
        waits = not target.github
        return None if waits else _unobserved_park(run, str(applied), state.observation)
    # A claimed applied source is revoked whatever else is held or newer.
    claimed = applied_source_claimed(applied, claimed_ids(run.task))
    if current != SOURCE_NONE:
        newer = not claimed and _newer_than_approval(run.task, state, current)
        if current == applied or newer:
            return None
        return _non_row_delta(run, target, body, current)
    if state.observation.held and not claimed:
        return _held_gate(run, state) if target.github else None
    if channel:
        return _revoke_claimed_source(run, body)
    if applied is None:
        run.book.update(applied=SOURCE_NONE)
    return None


def resume_gate(
    run: _Run, target: _McpTarget, resume: ResumeDraft, state: TrackerState
) -> GateOutcome | _Exit:
    """Classify the resumed round and run its delta branch, if any.

    Positive evidence only: a new row source is a row delta; a concrete
    comment or body source is a non-row delta when nothing channel-based was
    applied, or when the applied comment or body source is still observed and
    differs. A comment newer than the row approval is no delta (#4654). An
    applied comment or body source that is not observed parks.
    An unanswered decision park is re-emitted first, with no turn (#4256).
    Off GitHub neither of those two happens here: the turn runs first (#4601).
    """
    if target.github:
        parked = reemit_unanswered(
            run,
            state,
            synthesize=functools.partial(synthesize_fast_path_result, run, resume.body),
        )
        if parked is not None:
            return parked
    applied = run.book.block.applied
    current = state.source.current
    body = resume.body
    if current is None:
        if target.github and _is_channel_source(applied):
            return _unobserved_park(run, str(applied), state.observation)
        return GateOutcome(run, body, "resolutions_source_unobserved")
    if current.startswith(ROW_SOURCE_PREFIX):
        if applied != current:
            return _row_delta(run, target, body, current)
    else:
        delta = _channel_gate(run, target, body, state, current)
        if delta is not None:
            return delta
    return GateOutcome(run, body, fast_path_reason(run.task, body))


def settle_fingerprint(
    book: RoundBook, observation: TrackerObservation, *, row_delta: bool
) -> None:
    """Reset N on a ticket body or row delta; persist the fresh fingerprint.

    A comment never resets N (#4654): only the ``body_sha`` is compared.
    """
    fresh = observation.fingerprint
    if row_delta or observation.body_changed(book.block.last_evaluated):
        book.update(scan_round=0)
    if fresh is not None:
        book.update(last_evaluated=fresh)


def cap_check(book: RoundBook, status: str) -> bool:
    """Count an EXIT park round; True when the cap is reached (block instead)."""
    if status not in EXIT_STATUSES:
        return False
    if book.block.scan_round >= ROUND_CAP:
        return True
    book.update(scan_round=book.block.scan_round + 1)
    return False


def unconverged_details(result: AutoDevResult, observation: TrackerObservation) -> str:
    """The capped round's blocker details: the open items verbatim, N and the state."""
    items = [
        str(item.get("question") or item.get("claim") or item.get("premise") or item)
        for item in (*result.ambiguities, *result.premises)
    ]
    body_sha = observation.body_sha if observation.snapshot_read else "unobserved"
    return (
        f"the resumed scan reached the round cap (N={ROUND_CAP}) with items still "
        f"open: {'; '.join(items) or 'none listed'} "
        f"(body_sha={body_sha})"
    )


__all__ = [
    "APPROVED_FINGERPRINT_MATCH",
    "EXIT_STATUSES",
    "ROUND_CAP",
    "GateOutcome",
    "RoundBook",
    "TrackerState",
    "cap_check",
    "fast_path_reason",
    "finish_row_delta",
    "resume_gate",
    "settle_fingerprint",
    "source_park",
    "synthesize_fast_path_result",
    "tracker_state",
    "unconverged_details",
]
