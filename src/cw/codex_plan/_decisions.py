"""Decisions park for the developer (RFC 0024 P4, #4256).

At the first binding Plan Reviewer review that leaves an open decision, the
round parks ``ambiguities_pending_resolution`` instead of revising. The
precedence, checked in :func:`cw.codex_plan._rounds._terminal`: the existing
non-ledger blocks, then a deadlock, then this park, then a Plan Soundness
block, then gap revision, then ``plan_review_unconverged``.

- :func:`park_exit` builds the park: one comment carrying every open
  decision at any severity, numbered from 1 independently of the finding
  ids, with a ``### Decision park <n>`` line naming the park's ordinal. The
  open gaps stay open and are not revised; no advisory station runs and the
  scan round counter is not charged. The ledger records the ordinal, the
  time and the item-to-finding map (:class:`~cw.plan_ledger.DecisionPark`).
- :func:`reemit_unanswered` re-emits that park on a requeue with no new
  resolution, no unapplied source and no tracker delta, with no model turn.
  While an unresolved claim holds the ticket's comment grants (#4598), a
  current ``none`` against an applied comment source is not unapplied, unless
  a session reported posting the applied comment itself.
- :func:`note_answered_decisions` attributes this dispatch's accepted
  settlements to the stored park; the ledger gate keeps a reviewer's
  ``resolved`` on a decision only for an attributed one.

A leaf: it imports the exits, the post, the settlement and approval helpers
and the ledger, and names the run and the resume state only for typing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.codex_plan._exits import _bound, _Exit, _write_draft_best_effort
from cw.codex_plan._ledger_review import open_finding_lines
from cw.codex_plan._post import render_park_comment
from cw.codex_plan._result import (
    PLAN_AMBIGUITIES_PENDING,
    STAGE_PLAN_REVIEWED,
    clean_plan_text,
    draft_fingerprint_on_disk,
)
from cw.codex_plan._tracker import COMMENT_SOURCE_PREFIX, SOURCE_NONE
from cw.codex_review import CODEX_ERROR
from cw.exceptions import CwError
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH
from cw.plan_ledger import (
    LedgerError,
    current_ledger,
    open_decisions,
    record_decision_park,
)
from cw.plan_review import (
    RESOLVE_NEXT_ACTION,
    answered_decision_ids,
    decision_items,
    source_times,
)
from cw.posted_comments import claimed_ids
from cw.stage_verification.plan_gates import has_approval_evidence

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._resume import TrackerState
    from cw.codex_plan._run import _Run
    from cw.codex_plan._settle import SettleOutcome
    from cw.codex_plan._tracker import TrackerObservation
    from cw.models import TicketTask
    from cw.plan_ledger import DecisionPark, LedgerFinding, PlanLedger


def readable_ledger(run: _Run) -> PlanLedger | None:
    """The row's ledger, or ``None`` when it cannot be read; commits nothing."""
    try:
        return current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError):
        return None


def _parked(
    run: _Run,
    base: AutoDevResult,
    plan_text: str,
    records: Sequence[LedgerFinding],
    ordinal: int,
    *,
    bind_draft: bool,
) -> tuple[AutoDevResult, str]:
    """The park result and its comment for *records* at *ordinal*."""
    parked = base.model_copy(
        update={
            "status": PLAN_AMBIGUITIES_PENDING,
            "ambiguities": decision_items(records),
            "premises": [],
            "next_actions": [RESOLVE_NEXT_ACTION],
            "blocker": None,
        }
    )
    result = _bound(run, parked, bind_draft=bind_draft)
    comment = render_park_comment(
        ticket_id=run.task.ticket_id,
        client_name=run.client.name,
        result=result,
        draft_body=clean_plan_text(plan_text),
        approved_fingerprint=run.task.plan_approved_fingerprint,
        advisory_findings=(),
        open_findings=open_finding_lines(run, exclude={r.id for r in records}),
        decision_ordinal=ordinal,
        comments=run.approval_notes,
    )
    return result, comment


def park_exit(
    run: _Run, result: AutoDevResult, plan_text: str, *, park_ordinal: int
) -> _Exit:
    """Park every open decision; *park_ordinal* is the last one in use.

    The park is the next ordinal. A ledger that cannot be read or recorded
    blocks ``codex_error`` and posts nothing.
    """
    fingerprint = _write_draft_best_effort(run, plan_text)
    ordinal = park_ordinal + 1
    try:
        records = open_decisions(current_ledger(run.client, run.task.ticket_id))
        record_decision_park(
            run.client,
            run.task.ticket_id,
            ordinal=ordinal,
            finding_ids=[record.id for record in records],
        )
    except (CwError, OSError) as exc:
        return run.blocked(
            STAGE_PLAN_REVIEWED,
            CODEX_ERROR,
            f"plan ledger not recorded: {type(exc).__name__}",
            plan_draft_fingerprint=fingerprint,
        )
    parked, comment = _parked(
        run, result, plan_text, records, ordinal, bind_draft=fingerprint is not None
    )
    return _Exit(parked, comment, run.worktree / PLAN_DRAFT_RELATIVE_PATH, "park")


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _unapplied_source(applied: str | None, current: str | None) -> bool:
    """A resolutions source the resume gate would treat as a delta."""
    if current is None or current == applied:
        return False
    return not (current == SOURCE_NONE and applied is None)


def applied_source_claimed(applied: str | None, claimed: Collection[str]) -> bool:
    """Whether the applied resolutions source is a comment a session reported."""
    return (
        applied is not None
        and applied.startswith(COMMENT_SOURCE_PREFIX)
        and applied.removeprefix(COMMENT_SOURCE_PREFIX) in claimed
    )


def _hold_hides_applied(run: _Run, state: TrackerState) -> bool:
    """Whether only the hold makes the applied comment source look gone (#4598).

    Never for a claimed one: its grant has to be revoked, so the round must go on
    to the resume gate.
    """
    applied = run.book.block.applied
    return (
        state.observation.held
        and state.source.current == SOURCE_NONE
        and applied is not None
        and applied.startswith(COMMENT_SOURCE_PREFIX)
        and not applied_source_claimed(applied, claimed_ids(run.task))
    )


def _quiet(run: _Run, state: TrackerState, park: DecisionPark) -> bool:
    """No tracker delta, no unapplied source, no resolution newer than the park."""
    if state.observation.body_changed(run.book.block.last_evaluated):
        return False
    if _unapplied_source(
        run.book.block.applied, state.source.current
    ) and not _hold_hides_applied(run, state):
        return False
    return not any(
        _utc(entry.recorded_at) > park.parked_at
        for entry in run.task.operator_resolutions
    )


def reemit_unanswered(
    run: _Run,
    body: str,
    state: TrackerState,
    *,
    synthesize: Callable[[], AutoDevResult],
) -> _Exit | None:
    """The stored decision park again, when nothing answered it; else ``None``.

    No turn runs and nothing is written. The comment posts only when the
    snapshot shows neither the park nor a later one.
    """
    ledger = readable_ledger(run)
    park = ledger.decision_park if ledger is not None else None
    if ledger is None or park is None:
        return None
    still_open = {record.id: record for record in open_decisions(ledger)}
    if any(finding_id not in still_open for finding_id in park.finding_ids):
        return None
    if not _quiet(run, state, park):
        return None
    records = [still_open[finding_id] for finding_id in park.finding_ids]
    bound = draft_fingerprint_on_disk(run.worktree) is not None
    result, comment = _parked(
        run, synthesize(), body, records, park.ordinal, bind_draft=bound
    )
    # Not when a later park hides it: that one is the ticket's newest question.
    post = comment if state.park.unposted_decision_body is not None else None
    return _Exit(result, post, run.worktree / PLAN_DRAFT_RELATIVE_PATH, "park")


def hardening_newer_than_approval(
    task: TicketTask, observation: TrackerObservation
) -> tuple[str, ...]:
    """The binding resolutions comments posted after the row approval, oldest first.

    Empty without a complete row approval. A comment whose time cannot be read is
    left out: cw cannot tell that it is newer.
    """
    approved = task.plan_approved_at
    if approved is None or not has_approval_evidence(task):
        return ()
    times = source_times((), observation.resolutions_comments)
    return tuple(cid for cid, created in times.items() if created > _utc(approved))


def stale_hardening_friction(
    task: TicketTask, observation: TrackerObservation
) -> tuple[str, ...]:
    """A line for each resolutions comment newer than the row approval.

    Such a comment is no delta, with a row entry or without one: the approved
    draft may not reflect it, and nothing revises the draft.
    """
    return tuple(
        f"hardening-newer-than-approval: comment {comment_id} may not be in the "
        "approved plan; record it with cw dev-queue resolve"
        for comment_id in hardening_newer_than_approval(task, observation)
    )


def note_answered_decisions(
    run: _Run, outcome: SettleOutcome, state: TrackerState
) -> None:
    """Add this dispatch's attributed decision answers to the run.

    Only the turn's accepted claims count: the draft's settled book keeps no
    source, so an earlier dispatch's settlement cannot be time-checked and is
    not carried over (fail closed). An unreadable ledger adds nothing; the
    ledger gate reports it.
    """
    ledger = readable_ledger(run)
    park = ledger.decision_park if ledger is not None else None
    if park is None:
        return
    times = source_times(
        run.task.operator_resolutions, state.observation.resolutions_comments
    )
    run.answered_decisions.update(
        answered_decision_ids(park, outcome.accepted, times, state.park.newest_body)
    )


__all__ = [
    "applied_source_claimed",
    "hardening_newer_than_approval",
    "note_answered_decisions",
    "park_exit",
    "readable_ledger",
    "reemit_unanswered",
    "stale_hardening_friction",
]
