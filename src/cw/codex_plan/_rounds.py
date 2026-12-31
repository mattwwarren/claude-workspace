"""The codex PLAN review rounds (RFC 0024 P3, #4254; P4, #4256).

A binding station block enters :func:`review_rounds`, which loops while the
stations still block, in this order:

1. ``plan_review_deadlock`` (the ledger stamped a deadlock): park; the blocker
   details name both sides and the rule.
2. An open decision on the ledger (a Plan Reviewer block with a decision
   section): the decision park (:func:`cw.codex_plan._decisions.park_exit`),
   ``ambiguities_pending_resolution``, with the open gaps left unrevised.
3. A block with no MUST_FIX lines (structural, capacity, an untrusted
   ledger, invalid statuses) goes back to the caller, which blocks on it.
4. A Plan Soundness MUST_FIX blocks ``plan_unsound`` at once.
5. After :data:`cw.plan_review.MAX_PLAN_REVISIONS` revisions,
   ``plan_review_unconverged``.
6. Otherwise one more revision: the reviser fixes or disputes each listed
   finding, the disputes and asked ids are recorded, then gate set B, the
   approval check and the binding stations run again.

The resolutions revision (the resume gate's, :mod:`cw.codex_plan._resume`)
never enters this loop, so it is not charged to the budget; nor is the
decision park charged to the scan round counter. A resumed dispatch after a
decision park starts a fresh revision budget.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from cw.auto_dev_result.schema._vocab import (
    PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON,
)
from cw.codex_plan._decisions import park_exit
from cw.codex_plan._exits import (
    _Exit,
    _gate,
    _park,
    _with_friction,
    _with_station_record,
    _write_draft_best_effort,
    binding_stations,
)
from cw.codex_plan._ledger_review import (
    binding_resolutions,
    record_revision_disputes,
)
from cw.codex_plan._reemit import repair_gate_set_b
from cw.codex_plan._result import (
    PARK_STATUSES,
    STAGE_PLAN_REVIEWED,
    draft_body,
    draft_fingerprint_on_disk,
)
from cw.codex_plan._revise import (
    BLOCKING_FRICTION_PREFIX,
    blocking_findings_exit,
    revise_plan,
)
from cw.codex_plan._stations import PLAN_REVIEWER, StationBlock
from cw.codex_plan._text_turn import (
    disputes_every,
    refusal_block,
    unchanged_draft_outcome,
)
from cw.codex_plan._turn_io import draft_turn
from cw.codex_review import CODEX_ERROR
from cw.exceptions import CwError
from cw.plan_fingerprint import (
    PLAN_DRAFT_FINGERPRINT_KEY,
    compute_plan_draft_fingerprint,
)
from cw.plan_review import (
    MAX_PLAN_REVISIONS,
    NextAction,
    next_action,
)
from cw.stage_verification.plan_gates import (
    CODEX_PLAN_ARTIFACT_MISSING,
    check_large_tier_approval,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._decisions import RoundPark
    from cw.codex_plan._result import FindingDispute
    from cw.codex_plan._run import _McpTarget, _Run
    from cw.codex_plan._stations import StationsOutcome
    from cw.codex_plan._text_turn import RevisionOutcome
    from cw.codex_plan._turn_io import DraftTurn
    from cw.plan_ledger import PlanLedger


def _deadlock_exit(run: _Run, plan_text: str, block: StationBlock) -> _Exit:
    fingerprint = _write_draft_best_effort(run, plan_text)
    exit_ = run.blocked(
        STAGE_PLAN_REVIEWED,
        block.reason,
        block.details,
        plan_draft_fingerprint=fingerprint,
    )
    result = _with_friction(
        exit_.result, [f"{BLOCKING_FRICTION_PREFIX}{PLAN_REVIEWER}"]
    )
    return _Exit(result)


def _unconverged(block: StationBlock) -> StationBlock:
    details = (
        f"plan review unresolved after {MAX_PLAN_REVISIONS} revisions:\n"
        + "\n".join(block.must_fix)
    )
    if block.decision_section:
        details = f"{details}\n{block.decision_section}"
    return dataclasses.replace(
        block, reason=PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON, details=details
    )


def _ledger_terminal(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    block: StationBlock,
    ledger: PlanLedger,
    revisions: int,
    park: RoundPark,
) -> _Exit | StationBlock:
    """A ledger-stamped block's end, by :func:`cw.plan_review.next_action`."""
    action = next_action(ledger, revisions)
    if action is NextAction.DEADLOCK:
        return _deadlock_exit(run, plan_text, block)
    if action is NextAction.DECISION_PARK:
        return park_exit(run, result, plan_text, park=park)
    if action is NextAction.UNCONVERGED:
        return blocking_findings_exit(
            run, plan_text, _unconverged(block), revision_ran=False
        )
    return block


def _terminal(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    stations: StationsOutcome,
    revisions: int,
    park: RoundPark,
) -> tuple[str, StationsOutcome] | _Exit | StationBlock:
    """The round's end, if it ends here; else the block one more revision fixes."""
    block = stations.block
    if block is None:
        return plan_text, stations
    if block.ledger is not None:
        exit_or_block = _ledger_terminal(
            run, result, plan_text, block, block.ledger, revisions, park
        )
        if isinstance(exit_or_block, StationBlock):
            return exit_or_block
        exit_ = exit_or_block
    elif not block.must_fix:
        return plan_text, stations
    elif block.role != PLAN_REVIEWER:
        exit_ = blocking_findings_exit(
            run, plan_text, block, revision_ran=revisions > 0
        )
    else:
        return block
    return _with_station_record(exit_, stations)


def _with_reviewed_draft(run: _Run, exit_: _Exit, held: DraftTurn) -> _Exit:
    """*exit_*, which rejects the revision, with the reviewed draft put back.

    No rejected text is left for the next dispatch to resume, and the result's
    fingerprint is that of the draft left on disk. A draft that cannot be put
    back keeps *held*'s record, and the result is stamped with no fingerprint
    (#4601).
    """
    held.restore()
    update = {PLAN_DRAFT_FINGERPRINT_KEY: draft_fingerprint_on_disk(run.worktree)}
    return _Exit(exit_.result.model_copy(update=update))


def _gated_revision(
    run: _Run, result: AutoDevResult, revised: str, target: _McpTarget
) -> str | _Exit:
    """Checkpoint *revised*, repair its format, then gate set B.

    Returns the text the gates accept, else the block that rejects the revision.
    A re-emitted text is checkpointed again before the gates run on it.
    """
    fingerprint = _write_draft_best_effort(run, revised)
    repaired = repair_gate_set_b(
        run,
        result,
        revised,
        target,
        stage=STAGE_PLAN_REVIEWED,
        fingerprint=fingerprint,
    )
    if isinstance(repaired, _Exit):
        return repaired
    if repaired != revised:
        _write_draft_best_effort(run, repaired)
    failure = _gate(result, repaired)
    if failure is not None:
        return run.gate_blocked(failure, STAGE_PLAN_REVIEWED)
    return repaired


def _accepted_revision(
    run: _Run,
    result: AutoDevResult,
    text: str,
    target: _McpTarget,
    *,
    reviewed: str,
    disputes: Sequence[FindingDispute],
    asked_ids: Sequence[str],
) -> str | _Exit:
    """The revised text gate set B and the unchanged check accept, else the block.

    The unchanged check runs on the text the repair left, which can be *reviewed*
    again: only a dispute of every one of *asked_ids* may leave the plan as it
    was.
    """
    revised = _gated_revision(run, result, text, target)
    if (
        isinstance(revised, str)
        and draft_body(revised) == draft_body(reviewed)
        and not disputes_every(asked_ids, disputes)
    ):
        return run.blocked(
            STAGE_PLAN_REVIEWED,
            CODEX_PLAN_ARTIFACT_MISSING,
            unchanged_draft_outcome("revision").reason,
        )
    return revised


def _after_revision(
    run: _Run, result: AutoDevResult, revised: str, *, prior: StationsOutcome
) -> tuple[str, StationsOutcome] | _Exit:
    """The approval check on an accepted revision, then the stations.

    A row approval of the pre-revision plan does not cover a revised one, which
    parks here. Every exit, and the returned outcome, carries *prior*'s station
    records (#4246).
    """
    check = check_large_tier_approval(
        result, run.task, compute_plan_draft_fingerprint(revised)
    )
    if check.result.status in PARK_STATUSES:
        return _park(run, revised, check, prior=prior)
    return revised, binding_stations(run, revised).carrying(prior)


def _failed_revision(
    run: _Run, plan_text: str, block: StationBlock, outcome: RevisionOutcome
) -> _Exit:
    """The block for a revision that gave no usable plan.

    The turn's own exit, a backend refusal and a draft it left missing or
    unchanged each block as such; a rejected plan keeps the findings' block.
    """
    if outcome.exit is not None:
        return outcome.exit
    if outcome.backend_refusal:
        reason, details = refusal_block(outcome, "the plan revision turn")
        return run.blocked(
            STAGE_PLAN_REVIEWED,
            reason,
            details,
            retry_eligible=True,
            plan_draft_fingerprint=_write_draft_best_effort(run, plan_text),
        )
    if outcome.artifact_missing:
        return run.blocked(
            STAGE_PLAN_REVIEWED,
            CODEX_PLAN_ARTIFACT_MISSING,
            outcome.reason,
            plan_draft_fingerprint=draft_fingerprint_on_disk(run.worktree),
        )
    return blocking_findings_exit(run, plan_text, block, revision_ran=True)


def _revise_once(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    stations: StationsOutcome,
    block: StationBlock,
    *,
    target: _McpTarget,
) -> tuple[str, StationsOutcome] | _Exit:
    """One findings revision of *block*, its ledger record, then the stations.

    The turn edits the draft in place, so the reviewed text is written first. Its
    recovery record is held until gate set B accepts the revision: the revision
    turn's own record ends with the turn.
    """
    if _write_draft_best_effort(run, plan_text) is None:
        exit_ = run.blocked(
            STAGE_PLAN_REVIEWED,
            CODEX_PLAN_ARTIFACT_MISSING,
            "the reviewed plan could not be written to .cw/plan-draft.md, so no "
            "revision ran",
        )
        return _with_station_record(exit_, stations)
    with draft_turn(
        run.worktree,
        client=run.client.name,
        ticket_id=run.task.ticket_id,
        log=run.posts,
    ) as held:
        outcome = revise_plan(
            run,
            target,
            body=plan_text,
            findings=block.must_fix,
            resolutions=binding_resolutions(run),
            sentinel_tier=result.scope.tier,
            asked_ids=block.asked_ids,
        )
        if outcome.text is None:
            exit_ = _failed_revision(run, plan_text, block, outcome)
            return _with_station_record(exit_, stations)
        try:
            record_revision_disputes(run, block.asked_ids, outcome.disputes)
        except (CwError, OSError) as exc:
            held.keep()
            exit_ = run.blocked(
                STAGE_PLAN_REVIEWED,
                CODEX_ERROR,
                f"plan ledger not recorded: {type(exc).__name__}",
                plan_draft_fingerprint=_write_draft_best_effort(run, outcome.text),
            )
            return _with_station_record(exit_, stations)
        revised = _accepted_revision(
            run,
            result,
            outcome.text,
            target,
            reviewed=plan_text,
            disputes=outcome.disputes,
            asked_ids=block.asked_ids,
        )
        if isinstance(revised, _Exit):
            rejected = _with_reviewed_draft(run, revised, held)
            return _with_station_record(rejected, stations)
        held.keep()
    return _after_revision(run, result, revised, prior=stations)


def review_rounds(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    stations: StationsOutcome,
    *,
    target: _McpTarget,
    park: RoundPark,
) -> tuple[str, StationsOutcome] | _Exit:
    """Step 1f.4 on a binding station block (see the module docstring).

    *park* numbers a decision park
    (:func:`cw.codex_plan._decisions.park_exit`).
    """
    revisions = 0
    while True:
        end = _terminal(run, result, plan_text, stations, revisions, park)
        if not isinstance(end, StationBlock):
            return end
        revisions += 1
        step = _revise_once(run, result, plan_text, stations, end, target=target)
        if isinstance(step, _Exit):
            return step
        plan_text, stations = step


__all__ = ["review_rounds"]
