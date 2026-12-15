"""The codex PLAN review rounds (RFC 0024 P3, #4254; P4, #4256).

A binding station block enters :func:`review_rounds`, which loops while the
stations still block, in this order:

1. ``plan_review_deadlock`` (the ledger stamped a deadlock): park with the
   ``## Blocking Review Findings`` comment naming both sides and the rule.
2. An open decision on the ledger (a Plan Reviewer block with a decision
   section): the decision park (:func:`cw.codex_plan._decisions.park_exit`),
   ``ambiguities_pending_resolution``, with the open gaps left unrevised.
3. A block with no MUST_FIX lines (structural, capacity, an untrusted
   ledger, invalid statuses) goes back to the caller, which blocks on it.
4. A Plan Soundness MUST_FIX blocks ``plan_unsound`` at once.
5. After :data:`MAX_PLAN_REVISIONS` revisions, ``plan_review_unconverged``.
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
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result.schema._vocab import (
    PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
    PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON,
)
from cw.codex_plan._approval import NO_APPROVAL, ApprovalFacts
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
    record_revision_disputes,
    resolve_command,
    row_resolutions,
)
from cw.codex_plan._reemit import repair_gate_set_b
from cw.codex_plan._result import PARK_STATUSES, STAGE_PLAN_REVIEWED
from cw.codex_plan._revise import (
    BLOCKING_FRICTION_PREFIX,
    blocking_findings_exit,
    revise_plan,
)
from cw.codex_plan._stations import PLAN_REVIEWER, StationBlock
from cw.codex_plan._text_turn import refusal_block
from cw.codex_review import CODEX_ERROR
from cw.exceptions import CwError
from cw.gh import BLOCKING_FINDINGS_HEADER
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH, compute_plan_draft_fingerprint
from cw.stage_verification.plan_gates import check_large_tier_approval

if TYPE_CHECKING:
    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._run import _McpTarget, _Run
    from cw.codex_plan._stations import StationsOutcome

#: The most findings revisions one dispatch runs before it parks unconverged.
MAX_PLAN_REVISIONS: Final = 3


def deadlock_comment(run: _Run, block: StationBlock) -> str:
    """The ``## Blocking Review Findings`` comment of a deadlock park."""
    sections = [
        BLOCKING_FINDINGS_HEADER,
        f"### {PLAN_REVIEWER} — deadlock",
        f"Release it with: {resolve_command(run)}",
        *block.must_fix,
    ]
    if block.decision_section:
        sections.append(block.decision_section)
    return "\n\n".join(sections) + "\n"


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
    return _Exit(
        result,
        deadlock_comment(run, block),
        run.worktree / PLAN_DRAFT_RELATIVE_PATH,
        "blocking",
    )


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


def _terminal(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    stations: StationsOutcome,
    revisions: int,
    park_ordinal: int,
) -> tuple[str, StationsOutcome] | _Exit | StationBlock:
    """The round's end, if it ends here; else the block one more revision fixes."""
    block = stations.block
    if block is None:
        return plan_text, stations
    if block.reason == PLAN_REVIEW_DEADLOCK_BLOCKER_REASON:
        exit_ = _deadlock_exit(run, plan_text, block)
    elif block.decision_section and block.role == PLAN_REVIEWER:
        exit_ = park_exit(run, result, plan_text, park_ordinal=park_ordinal)
    elif not block.must_fix:
        return plan_text, stations
    elif block.role != PLAN_REVIEWER:
        exit_ = blocking_findings_exit(
            run, plan_text, block, revision_ran=revisions > 0
        )
    elif revisions >= MAX_PLAN_REVISIONS:
        exit_ = blocking_findings_exit(
            run, plan_text, _unconverged(block), revision_ran=False
        )
    else:
        return block
    return _with_station_record(exit_, stations)


def _after_revision(
    run: _Run,
    result: AutoDevResult,
    revised: str,
    approval: ApprovalFacts,
    target: _McpTarget,
    *,
    prior: StationsOutcome,
) -> tuple[str, StationsOutcome] | _Exit:
    """Checkpoint, format repair, gate set B, the approval check, then the stations.

    The approval facts were established on the pre-revision plan; a revised
    plan that no longer matches the parked fingerprint consumes a comment
    approval here (#3465 R4). A re-emitted text is checkpointed again before
    the gates run on it. Every exit, and the returned outcome, carries
    *prior*'s station records (#4246).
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
        return _with_station_record(repaired, prior)
    if repaired != revised:
        revised = repaired
        _write_draft_best_effort(run, revised)
    failure = _gate(result, revised)
    if failure is not None:
        return _with_station_record(
            run.gate_blocked(failure, STAGE_PLAN_REVIEWED), prior
        )
    check = check_large_tier_approval(
        result,
        run.task,
        compute_plan_draft_fingerprint(revised),
        alternate=approval.alternate,
        comment=approval.comment_approval(revised),
    )
    if check.result.status in PARK_STATUSES:
        return _park(run, revised, check, prior=prior)
    return revised, binding_stations(run, revised).carrying(prior)


def _revise_once(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    stations: StationsOutcome,
    block: StationBlock,
    *,
    target: _McpTarget,
    approval: ApprovalFacts,
) -> tuple[str, StationsOutcome] | _Exit:
    """One findings revision of *block*, its ledger record, then the stations."""
    outcome = revise_plan(
        run,
        target,
        body=plan_text,
        findings=block.must_fix,
        resolutions=row_resolutions(run),
        sentinel_tier=result.scope.tier,
    )
    if outcome.exit is not None:
        return _with_station_record(outcome.exit, stations)
    if outcome.backend_refusal:
        reason, details = refusal_block(outcome, "the plan revision turn")
        exit_ = run.blocked(
            STAGE_PLAN_REVIEWED,
            reason,
            details,
            retry_eligible=True,
            plan_draft_fingerprint=_write_draft_best_effort(run, plan_text),
        )
        return _with_station_record(exit_, stations)
    if outcome.text is None:
        exit_ = blocking_findings_exit(run, plan_text, block, revision_ran=True)
        return _with_station_record(exit_, stations)
    try:
        record_revision_disputes(run, block.asked_ids, outcome.disputes)
    except (CwError, OSError) as exc:
        exit_ = run.blocked(
            STAGE_PLAN_REVIEWED,
            CODEX_ERROR,
            f"plan ledger not recorded: {type(exc).__name__}",
            plan_draft_fingerprint=_write_draft_best_effort(run, outcome.text),
        )
        return _with_station_record(exit_, stations)
    return _after_revision(run, result, outcome.text, approval, target, prior=stations)


def review_rounds(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    stations: StationsOutcome,
    *,
    target: _McpTarget,
    approval: ApprovalFacts = NO_APPROVAL,
    park_ordinal: int = 0,
) -> tuple[str, StationsOutcome] | _Exit:
    """Step 1f.4 on a binding station block (see the module docstring).

    *park_ordinal* is the round's park comment count; a decision park is the
    next one.
    """
    revisions = 0
    while True:
        end = _terminal(run, result, plan_text, stations, revisions, park_ordinal)
        if not isinstance(end, StationBlock):
            return end
        revisions += 1
        step = _revise_once(
            run, result, plan_text, stations, end, target=target, approval=approval
        )
        if isinstance(step, _Exit):
            return step
        plan_text, stations = step


__all__ = ["MAX_PLAN_REVISIONS", "deadlock_comment", "review_rounds"]
