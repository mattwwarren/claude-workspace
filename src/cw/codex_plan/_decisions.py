"""Decisions park for the developer (RFC 0024 P4, #4256).

At the first binding Plan Reviewer review that leaves an open decision, the
round parks ``ambiguities_pending_resolution`` instead of revising. The
precedence, checked in :func:`cw.codex_plan._rounds._terminal`: the existing
non-ledger blocks, then a deadlock, then this park, then a Plan Soundness
block, then gap revision, then ``plan_review_unconverged``.

- :func:`park_exit` builds the park: every open decision at any severity,
  numbered from 1 independently of the finding ids. No turn authors it and cw
  posts nothing, so a friction token says the park is not on the ticket;
  ``cw plan-comment --decision-park`` prints it for the orchestrator session
  to post (#4601). The open gaps stay open and are not revised; no advisory
  station runs and the scan round counter is not charged. The ledger records
  the ordinal, the time and the item-to-finding map
  (:class:`~cw.plan_ledger.DecisionPark`).
- :func:`reemit_unanswered` re-emits that park on a requeue with no new
  resolution, no unapplied source and no tracker delta, with no model turn.
  While an unresolved claim holds the ticket's comment grants (#4598), a
  current ``none`` against an applied comment source is not unapplied, unless
  a session reported posting the applied comment itself.
- :func:`standing_park` is the non-GitHub form of that rule, judged after the
  turn (#4601): :func:`park_exit` then repeats the park under its own number
  and records nothing, unless the reviews added a MUST_FIX finding or changed
  which decisions are open.
- :func:`note_answered_decisions` attributes this dispatch's accepted
  settlements to the stored park; the ledger gate keeps a reviewer's
  ``resolved`` on a decision only for an attributed one.

A leaf: it imports the exits, the settlement and approval helpers
and the ledger, and names the run and the resume state only for typing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.codex_plan._exits import (
    _bound,
    _Exit,
    _with_friction,
    _write_draft_best_effort,
)
from cw.codex_plan._result import (
    PLAN_AMBIGUITIES_PENDING,
    STAGE_PLAN_REVIEWED,
    draft_fingerprint_on_disk,
)
from cw.codex_plan._tracker import COMMENT_SOURCE_PREFIX, SOURCE_NONE
from cw.codex_review import CODEX_ERROR
from cw.exceptions import CwError
from cw.plan_ledger import (
    LedgerError,
    current_ledger,
    open_decisions,
    record_decision_park,
)
from cw.plan_review import (
    DECISION_PARK_UNPOSTED_PREFIX,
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
    from cw.codex_plan._run import _Run
    from cw.codex_plan._settle import SettleOutcome
    from cw.codex_plan._tracker import TrackerObservation
    from cw.codex_plan._turn_io import TrackerState
    from cw.models import TicketTask
    from cw.plan_fingerprint import LeadingBlock
    from cw.plan_ledger import DecisionPark, LedgerFinding, PlanLedger


@dataclass(frozen=True)
class RoundPark:
    """What a round hands its decision park.

    *last_ordinal* is the last park number in use. *standing* is
    :func:`standing_park`'s ledger, and *unposted* says its park is not on the
    ticket.
    """

    last_ordinal: int
    standing: PlanLedger | None = None
    unposted: bool = False


def readable_ledger(run: _Run) -> PlanLedger | None:
    """The row's ledger, or ``None`` when it cannot be read; commits nothing."""
    try:
        return current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError):
        return None


def _parked(
    run: _Run,
    base: AutoDevResult,
    records: Sequence[LedgerFinding],
    *,
    bind_draft: bool,
) -> AutoDevResult:
    """The park result for *records*."""
    parked = base.model_copy(
        update={
            "status": PLAN_AMBIGUITIES_PENDING,
            "ambiguities": decision_items(records),
            "premises": [],
            "next_actions": [RESOLVE_NEXT_ACTION],
            "blocker": None,
        }
    )
    return _bound(run, parked, bind_draft=bind_draft)


def _unposted(result: AutoDevResult, ordinal: int) -> AutoDevResult:
    """*result* saying the decision park at *ordinal* is not on the ticket."""
    return _with_friction(result, [f"{DECISION_PARK_UNPOSTED_PREFIX}{ordinal}"])


def _park_records(ledger: PlanLedger, park: DecisionPark) -> list[LedgerFinding] | None:
    """*park*'s records in its item order; ``None`` once one is no longer open."""
    still_open = {record.id: record for record in open_decisions(ledger)}
    if any(finding_id not in still_open for finding_id in park.finding_ids):
        return None
    return [still_open[finding_id] for finding_id in park.finding_ids]


def _repeated(
    standing: PlanLedger | None, ledger: PlanLedger
) -> list[LedgerFinding] | None:
    """The records of *standing*'s park when the reviews left it as it was.

    ``None`` when they added a MUST_FIX finding or changed which decisions are
    open. A lower-severity remark changes neither. The severity is the one the
    reviewer filed: on an unchanged plan the delta rule carries every new gap
    below the gating bar.
    """
    if standing is None or standing.decision_park is None:
        return None
    known = {finding.id for finding in standing.findings}
    if any(
        finding.id not in known and finding.original_severity == "MUST_FIX"
        for finding in ledger.findings
    ):
        return None
    records = _park_records(ledger, standing.decision_park)
    if records is None or len(records) != len(open_decisions(ledger)):
        return None
    return records


def _record_or_repeat(
    run: _Run, park: RoundPark
) -> tuple[list[LedgerFinding], int, bool]:
    """This round's park: its records, its ordinal and whether it is unposted.

    A repeated park writes nothing. A new one takes the next ordinal and is
    recorded; no turn has posted it.
    """
    ledger = current_ledger(run.client, run.task.ticket_id)
    repeated = _repeated(park.standing, ledger)
    if repeated is not None:
        return repeated, park.last_ordinal, park.unposted
    records = list(open_decisions(ledger))
    ordinal = park.last_ordinal + 1
    record_decision_park(
        run.client,
        run.task.ticket_id,
        ordinal=ordinal,
        finding_ids=[record.id for record in records],
    )
    return records, ordinal, True


def park_exit(
    run: _Run, result: AutoDevResult, plan_text: str, *, park: RoundPark
) -> _Exit:
    """Park every open decision, under the next ordinal or the standing one.

    A ledger that cannot be read or recorded blocks ``codex_error``.
    """
    fingerprint = _write_draft_best_effort(run, plan_text)
    try:
        records, ordinal, unposted = _record_or_repeat(run, park)
    except (CwError, OSError) as exc:
        return run.blocked(
            STAGE_PLAN_REVIEWED,
            CODEX_ERROR,
            f"plan ledger not recorded: {type(exc).__name__}",
            plan_draft_fingerprint=fingerprint,
        )
    parked = _parked(run, result, records, bind_draft=fingerprint is not None)
    return _Exit(_unposted(parked, ordinal) if unposted else parked)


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


def _hold_hides_applied(run: _Run, block: LeadingBlock, state: TrackerState) -> bool:
    """Whether only the hold makes the applied comment source look gone (#4598).

    Never for a claimed one: its grant has to be revoked, so the round must go on
    to the resume gate.
    """
    applied = block.applied
    return (
        state.observation.held
        and state.source.current == SOURCE_NONE
        and applied is not None
        and applied.startswith(COMMENT_SOURCE_PREFIX)
        and not applied_source_claimed(applied, claimed_ids(run.task))
    )


def _unanswered(
    run: _Run, block: LeadingBlock, state: TrackerState, park: DecisionPark
) -> bool:
    """No unapplied source and no resolution newer than the park.

    *block* is the draft's leading block the round is judged against. The ticket
    body is the caller's to compare.
    """
    if _unapplied_source(
        block.applied, state.source.current
    ) and not _hold_hides_applied(run, block, state):
        return False
    return not any(
        _utc(entry.recorded_at) > park.parked_at
        for entry in run.task.operator_resolutions
    )


def reemit_unanswered(
    run: _Run,
    state: TrackerState,
    *,
    synthesize: Callable[[], AutoDevResult],
) -> _Exit | None:
    """The stored decision park again, when nothing answered it; else ``None``.

    No turn runs and nothing is written. The friction token is added only when
    the ticket does not show the park.
    """
    ledger = readable_ledger(run)
    park = ledger.decision_park if ledger is not None else None
    if ledger is None or park is None:
        return None
    records = _park_records(ledger, park)
    block = run.book.block
    if (
        records is None
        or state.observation.body_changed(block.last_evaluated)
        or not _unanswered(run, block, state, park)
    ):
        return None
    bound = draft_fingerprint_on_disk(run.worktree) is not None
    result = _parked(run, synthesize(), records, bind_draft=bound)
    if state.park.decision_unposted:
        result = _unposted(result, park.ordinal)
    return _Exit(result)


def standing_park(
    run: _Run, state: TrackerState, block: LeadingBlock | None
) -> PlanLedger | None:
    """The ledger of a round whose decision park nothing answered or passed.

    For a non-GitHub resumed round after its turn (#4601): *state* is the
    post-turn one and *block* the draft's leading block from before the resume
    gate, so a source the gate applied in this dispatch still counts as news.
    ``None`` for *block* (any other round) stands for nothing. Taken before the
    reviews run; :func:`park_exit` compares it with what they leave.

    A park with an item already resolved was answered, so it does not stand even
    if the reviews reopen that item. A block with no recorded body says nothing
    about a body change: an earlier turn may have stored no snapshot.
    """
    if block is None:
        return None
    ledger = readable_ledger(run)
    park = ledger.decision_park if ledger is not None else None
    if ledger is None or park is None or state.park.last_ordinal != park.ordinal:
        return None
    if _park_records(ledger, park) is None:
        return None
    recorded = block.last_evaluated
    if recorded is not None and state.observation.body_changed(recorded):
        return None
    return ledger if _unanswered(run, block, state, park) else None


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
    "RoundPark",
    "applied_source_claimed",
    "hardening_newer_than_approval",
    "note_answered_decisions",
    "park_exit",
    "readable_ledger",
    "reemit_unanswered",
    "stale_hardening_friction",
    "standing_park",
]
