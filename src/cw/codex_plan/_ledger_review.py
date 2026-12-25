"""The Plan Reviewer's findings-ledger gate (RFC 0024 P3, #4254).

The codex PLAN stations call this module around the Plan Reviewer:

- :func:`reviewer_context` turns the row's ledger into the station block the
  reviewer reads (open and resolved ids, changed sections, the operator's
  resolutions).
- :func:`reviewer_gate` records the reviewer's outcome (binding or advisory)
  and returns the ledger's verdict: invalid statuses, a deadlock, open
  blocking gaps or open decisions. A binding ledger failure blocks
  ``codex_error``; an advisory one, an untrusted ledger included, is a
  friction token only (#4397), as is an advisory reviewer whose output was
  unusable. Before a valid
  binding review is recorded, a ``resolved`` on a decision this dispatch
  did not attribute an answer to is recorded ``open`` instead (#4256).
- :func:`record_revision_disputes` records one revise turn's disputes and the
  ids it was asked to fix.
- :func:`advisory_failure_lines` renders an advisory run's failure tokens for
  the park comment.

It never imports ``cw.codex_plan._exits``: the exits and the round loop both
sit above it. Logs carry ids and exception classes only, never finding text.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result.schema._vocab import (
    PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
    PLAN_UNREVIEWABLE_BLOCKER_REASON,
)
from cw.codex_plan._result import draft_body
from cw.codex_plan._stations import PLAN_REVIEWER, StationBlock
from cw.codex_review import CODEX_ERROR
from cw.exceptions import CwError
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import (
    LedgerError,
    LedgerUntrustedError,
    PlanLedger,
    blocking_gaps,
    coerce_decision_statuses,
    current_ledger,
    ignored_statuses,
    record_revision,
    record_station_review,
    status_errors,
)
from cw.plan_review import (
    ADVISORY_UNUSABLE_PREFIX,
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_STATION_WRITE_RESTORED_PREFIX,
    PLAN_STATUS_IGNORED_PREFIX,
    kept_disputes,
)
from cw.plan_review import _view as view

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from cw.codex_plan._result import FindingDispute
    from cw.codex_plan._run import _Run
    from cw.codex_plan._stations import ReviewerGate, StationsOutcome

_log = logging.getLogger(__name__)


def row_resolutions(run: _Run) -> str | None:
    """The row's operator resolutions, oldest first, as ``- Round N:`` lines."""
    ordered = sorted(run.task.operator_resolutions, key=lambda r: r.round)
    return "\n".join(f"- Round {r.round}: {r.text}" for r in ordered) or None


def not_recorded(run: _Run, exc: Exception) -> None:
    """Log and record a ledger write that did not happen, as a friction token."""
    _log.warning(
        "plan ledger not recorded ticket_id=%s client=%s error=%s",
        run.task.ticket_id,
        run.client.name,
        type(exc).__name__,
    )
    run.ledger_friction.append(f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}{type(exc).__name__}")


def resolve_command(run: _Run) -> str:
    """The command that records an operator resolution on this row."""
    return view.resolve_command_text(run.task.ticket_id, run.client.name)


def reviewer_context(run: _Run, plan_text: str) -> str:
    """The Plan Reviewer's ledger block; ``""`` on a clean first pass.

    An unreadable ledger also gives ``""``, on either kind of run, and records
    a friction token (#4397): the reviewer still runs, and the record step
    decides what the failure means.
    """
    try:
        ledger = current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError) as exc:
        _log.warning(
            "plan ledger context unavailable ticket_id=%s client=%s error=%s",
            run.task.ticket_id,
            run.client.name,
            type(exc).__name__,
        )
        run.ledger_friction.append(
            f"{PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX}{type(exc).__name__}"
        )
        return ""
    return view.reviewer_context(ledger, plan_text, row_resolutions(run))


def open_finding_lines(run: _Run, *, exclude: Collection[str] = ()) -> list[str]:
    """One line per open ledger finding, for a park comment; ``[]`` unreadable.

    *exclude* names ids the comment already lists (a decision park's items).
    """
    try:
        ledger = current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError):
        return []
    return view.open_finding_lines(ledger, exclude=exclude)


#: The tokens a park comment lists under ``### Advisory run failures`` (#4397).
_ADVISORY_FAILURE_PREFIXES: Final = (
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX,
    ADVISORY_UNUSABLE_PREFIX,
    PLAN_STATION_WRITE_RESTORED_PREFIX,
)
#: What the operator does about a reverted write. The guard cannot tell the
#: station's write from an edit someone else made during the turn.
_RECOVER_WRITE: Final = (
    " (the write was reverted, along with any other edit made during the turn;"
    " run `cw event tail --type read_only_role.refused` for the pinned ref and"
    " recover anything worth keeping from it)"
)


def advisory_failure_lines(tokens: Sequence[str]) -> list[str]:
    """The park comment's failure lines for one advisory run's friction *tokens*.

    Every other token of the run (a delta downgrade, for one) is left out.
    """
    return [
        f"- {token}"
        + (
            _RECOVER_WRITE
            if token.startswith(PLAN_STATION_WRITE_RESTORED_PREFIX)
            else ""
        )
        for token in tokens
        if token.startswith(_ADVISORY_FAILURE_PREFIXES)
    ]


def _record(
    run: _Run, plan_text: str, stations: StationsOutcome, *, binding: bool
) -> tuple[PlanLedger, PlanLedger, tuple[str, ...]]:
    """Record the review: the ledger before and after, and the status errors."""
    before = current_ledger(run.client, run.task.ticket_id)
    errors = (
        status_errors(before, stations.statuses)
        if binding and stations.plan_reviewed
        else ()
    )
    statuses = stations.statuses
    if binding and stations.plan_reviewed and not errors:
        statuses, coerced = coerce_decision_statuses(
            before, statuses, run.answered_decisions
        )
        run.ledger_friction.extend(
            f"{PLAN_DECISION_UNATTRIBUTED_PREFIX}{PLAN_REVIEWER} {finding_id}"
            " reason=no_attributable_answer"
            for finding_id in coerced
        )
    after = record_station_review(
        run.client,
        run.task.ticket_id,
        station=PLAN_REVIEWER,
        plan_text=plan_text,
        draft_fingerprint=compute_plan_draft_fingerprint(draft_body(plan_text)),
        findings=view.reviewed_findings(
            stations.reviewer_findings, stations.assessments, stations.causes
        ),
        reviewed=stations.plan_reviewed and not errors,
        binding=binding,
        statuses=statuses,
    )
    return before, after, errors


def _deadlock_block(run: _Run, ledger: PlanLedger, decisions: str) -> StationBlock:
    return StationBlock(
        PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
        view.deadlock_details(ledger, resolve_command(run), decisions),
        retry_eligible=False,
        role=PLAN_REVIEWER,
        must_fix=view.deadlock_entries(ledger),
        decision_section=decisions,
        ledger=ledger,
    )


def ledger_verdict(run: _Run, ledger: PlanLedger) -> StationBlock | None:
    """The ledger's block after a valid binding review, or ``None`` when clear.

    The block carries *ledger*, so the round loop decides its next action
    with :func:`cw.plan_review.next_action`.
    """
    decisions = view.decision_section(ledger, resolve_command(run))
    if ledger.deadlocked_ids:
        return _deadlock_block(run, ledger, decisions)
    gaps = blocking_gaps(ledger)
    if gaps:
        return StationBlock(
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            view.gap_details(ledger, decisions),
            retry_eligible=False,
            restates_findings=True,
            role=PLAN_REVIEWER,
            must_fix=view.gap_lines(ledger),
            asked_ids=tuple(record.id for record in gaps),
            decision_section=decisions,
            ledger=ledger,
        )
    if decisions:
        return StationBlock(
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            decisions,
            retry_eligible=False,
            role=PLAN_REVIEWER,
            decision_section=decisions,
            ledger=ledger,
        )
    return None


def _untrusted_block(run: _Run, exc: LedgerUntrustedError) -> StationBlock:
    _log.warning(
        "plan ledger untrusted ticket_id=%s client=%s reason=%s",
        run.task.ticket_id,
        run.client.name,
        exc.reason,
    )
    return StationBlock(
        CODEX_ERROR, f"plan ledger untrusted: {exc.reason}", retry_eligible=False
    )


def _recorded(
    run: _Run, plan_text: str, stations: StationsOutcome, *, binding: bool
) -> tuple[PlanLedger, tuple[str, ...]] | StationBlock | None:
    """Record the review; the ledger and status errors, or the failure's block.

    Any failure of an advisory record, an untrusted ledger included, is a
    friction token and ``None``: it keeps the park (#4397).
    """
    try:
        before, after, errors = _record(run, plan_text, stations, binding=binding)
    except (CwError, OSError) as exc:
        if binding and isinstance(exc, LedgerUntrustedError):
            return _untrusted_block(run, exc)
        not_recorded(run, exc)
        if not binding:
            return None
        details = f"plan ledger not recorded: {type(exc).__name__}"
        return StationBlock(CODEX_ERROR, details, retry_eligible=False)
    run.ledger_friction.extend(view.delta_tokens(before, after))
    if binding and not errors:
        run.ledger_friction.extend(
            f"{PLAN_STATUS_IGNORED_PREFIX}{PLAN_REVIEWER} {finding_id}"
            " reason=already_resolved"
            for finding_id in ignored_statuses(before, stations.statuses)
        )
    return after, errors


def _judge(
    run: _Run, stations: StationsOutcome, plan_text: str, *, binding: bool
) -> StationBlock | None:
    if not binding and stations.unusable is not None:
        run.ledger_friction.append(
            f"{ADVISORY_UNUSABLE_PREFIX}{stations.unusable.value}"
        )
    if not stations.reviewer_findings and not stations.plan_reviewed:
        return None
    recorded = _recorded(run, plan_text, stations, binding=binding)
    if recorded is None or isinstance(recorded, StationBlock):
        return recorded
    if not binding:
        return None
    after, errors = recorded
    if errors:
        return StationBlock(
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            f"{PLAN_REVIEWER} returned invalid statuses: " + "; ".join(errors),
            retry_eligible=False,
            role=PLAN_REVIEWER,
        )
    if not stations.plan_reviewed:
        return None
    return ledger_verdict(run, after)


def reviewer_gate(run: _Run, plan_text: str, *, binding: bool) -> ReviewerGate:
    """The Plan Reviewer's ledger gate for one station run over *plan_text*."""

    def gate(stations: StationsOutcome) -> StationBlock | None:
        return _judge(run, stations, plan_text, binding=binding)

    return gate


def record_revision_disputes(
    run: _Run, asked_ids: Sequence[str], disputes: Sequence[FindingDispute]
) -> PlanLedger:
    """Record one revise turn: the first non-blank dispute per asked id.

    An unlisted, duplicate or blank dispute is a friction token. The codex
    lane keeps its own revision counter, so ``revisions_used`` is not
    counted. Raises whatever the ledger write raises.
    """
    kept, tokens = kept_disputes(asked_ids, disputes)
    run.ledger_friction.extend(tokens)
    return record_revision(
        run.client,
        run.task.ticket_id,
        asked_ids=asked_ids,
        disputes=kept,
        count_revision=False,
    )


__all__ = [
    "advisory_failure_lines",
    "ledger_verdict",
    "not_recorded",
    "open_finding_lines",
    "record_revision_disputes",
    "resolve_command",
    "reviewer_context",
    "reviewer_gate",
    "row_resolutions",
]
