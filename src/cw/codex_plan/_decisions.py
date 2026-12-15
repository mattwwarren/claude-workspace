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
- :func:`note_answered_decisions` attributes this dispatch's accepted
  settlements to the stored park; the ledger gate keeps a reviewer's
  ``resolved`` on a decision only for an attributed one.

A leaf: it imports the exits, the post, the settlement and approval helpers
and the ledger, and names the run and the resume state only for typing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from cw.codex_plan._approval import parse_time
from cw.codex_plan._exits import _bound, _Exit, _write_draft_best_effort
from cw.codex_plan._ledger_review import open_finding_lines
from cw.codex_plan._post import decision_park_heading, render_park_comment
from cw.codex_plan._result import (
    PLAN_AMBIGUITIES_PENDING,
    STAGE_PLAN_REVIEWED,
    clean_plan_text,
    draft_fingerprint_on_disk,
)
from cw.codex_plan._settle import ROW_SETTLEMENT_PREFIX, parse_item_id
from cw.codex_plan._tracker import SOURCE_NONE
from cw.codex_review import CODEX_ERROR
from cw.exceptions import CwError
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH
from cw.plan_ledger import (
    LedgerError,
    current_ledger,
    open_decisions,
    record_decision_park,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._result import PlanSettlement
    from cw.codex_plan._resume import TrackerState
    from cw.codex_plan._run import _Run
    from cw.codex_plan._settle import SettleOutcome
    from cw.models.operator_resolution import OperatorResolution
    from cw.plan_ledger import DecisionPark, LedgerFinding

#: The next action of a decision park, as the PLAN contract names it.
RESOLVE_NEXT_ACTION: Final = "user_resolve_ambiguities"
#: The second alternative every decision item offers.
ALT_OTHER: Final = "(b) other: see the resolution text"
_NO_SUMMARY: Final = "(no summary)"
_ANSWER_LETTER: Final = "A"


def _one_line(text: str) -> str:
    """*text* with every whitespace run collapsed, so it stays one item line."""
    return " ".join(text.split())


def decision_items(records: Sequence[LedgerFinding]) -> list[dict[str, Any]]:
    """One park item per decision, in ledger order; no finding id in any value."""
    items: list[dict[str, Any]] = []
    for record in records:
        fix = _one_line(record.suggested_fix)
        items.append(
            {
                "question": _one_line(record.summary) or _NO_SUMMARY,
                "plan_assumption": fix,
                "alternatives": [f"(a) {fix}", ALT_OTHER],
                "why_it_matters": _one_line(record.consequence),
                "ticket_evidence": _one_line(record.evidence),
            }
        )
    return items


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
    )
    return result, comment


def park_exit(
    run: _Run, result: AutoDevResult, plan_text: str, *, park_ordinal: int
) -> _Exit:
    """Park every open decision; *park_ordinal* is the snapshot's park count.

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


def _quiet(run: _Run, state: TrackerState, park: DecisionPark) -> bool:
    """No tracker delta, no unapplied source, no resolution newer than the park."""
    fresh = state.observation.fingerprint
    if fresh is not None and fresh != run.book.block.last_evaluated:
        return False
    if _unapplied_source(run.book.block.applied, state.source.current):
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
    snapshot does not already show the park (its ordinal is behind).
    """
    try:
        ledger = current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError):
        return None
    park = ledger.decision_park
    if park is None:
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
    post = comment if state.park.ordinal < park.ordinal else None
    return _Exit(result, post, run.worktree / PLAN_DRAFT_RELATIVE_PATH, "park")


def source_times(
    resolutions: Sequence[OperatorResolution],
    comments: Sequence[Mapping[str, object]],
) -> dict[str, datetime]:
    """Each settlement source's time: ``row:<round>`` and comment ids.

    A naive row time is UTC; a comment whose ``createdAt`` cannot be parsed
    is left out, so a claim from it is not attributable (fail closed).
    """
    times = {
        f"{ROW_SETTLEMENT_PREFIX}{entry.round}": _utc(entry.recorded_at)
        for entry in resolutions
    }
    for comment in comments:
        created = parse_time(comment.get("createdAt"))
        if created is not None:
            times[str(comment["id"])] = created
    return times


def answered_decision_ids(
    park: DecisionPark,
    accepted: Sequence[PlanSettlement],
    times: Mapping[str, datetime],
    newest_body: str | None,
) -> frozenset[str]:
    """The decision ids *accepted* settlements answer for the stored *park*.

    The newest park comment must be this decision park (it carries the
    ``### Decision park <n>`` line); each claim must name an ``A`` item of
    the park's ordinal and number, from a source strictly newer than the
    park.
    """
    heading = decision_park_heading(park.ordinal)
    if newest_body is None or heading not in newest_body.splitlines():
        return frozenset()
    answered: set[str] = set()
    for claim in accepted:
        parsed = parse_item_id(claim.item_id)
        if parsed is None:
            continue
        ordinal, letter, number = parsed
        if letter != _ANSWER_LETTER or ordinal != park.ordinal:
            continue
        if not 1 <= number <= len(park.finding_ids):
            continue
        at = times.get(claim.source)
        if at is not None and at > park.parked_at:
            answered.add(park.finding_ids[number - 1])
    return frozenset(answered)


def note_answered_decisions(
    run: _Run, outcome: SettleOutcome, state: TrackerState
) -> None:
    """Add this dispatch's attributed decision answers to the run.

    Only the turn's accepted claims count: the draft's settled book keeps no
    source, so an earlier dispatch's settlement cannot be time-checked and is
    not carried over (fail closed). An unreadable ledger adds nothing; the
    ledger gate reports it.
    """
    if not outcome.accepted:
        return
    try:
        ledger = current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError):
        return
    park = ledger.decision_park
    if park is None:
        return
    times = source_times(run.task.operator_resolutions, state.observation.comments)
    run.answered_decisions.update(
        answered_decision_ids(park, outcome.accepted, times, state.park.newest_body)
    )


__all__ = [
    "ALT_OTHER",
    "RESOLVE_NEXT_ACTION",
    "answered_decision_ids",
    "decision_items",
    "note_answered_decisions",
    "park_exit",
    "reemit_unanswered",
    "source_times",
]
