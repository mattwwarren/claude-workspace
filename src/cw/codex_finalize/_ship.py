"""The codex FINALIZE ship tail (split out of :mod:`cw.codex_finalize._run`, #4174).

Mergeability (with the union repair and, on a run that created the PR or found its
description pending, the semantic auto-resolve), Step 4d's review artifacts, the
fence, the seam check, the arm (repairing a recognised refusal at most once per
kind), the verification and the shipped payload. :mod:`cw.codex_finalize._run`
keeps the ordered flow and calls :func:`_arm_and_ship` once a PR is bound.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

from cw.codex_review import STAGE5_POST_CREATE
from cw.gh import fetch_pr_head
from cw.models import HOOK_CONTEXT_RELATIVE_PATH, OrchestratorEventType
from cw.models.enums import StageIdentifier
from cw.stage_verification.finalize_arm import (
    PR_CONFLICTING_PREFIX,
    arm,
    check_automerge_allowed,
    mark_adopted_ready,
    verify_pr_state,
)
from cw.stage_verification.finalize_changelog_repair import (
    MergeabilityOutcome,
    check_mergeability_repairing,
    repair_arm_refusal,
)
from cw.stage_verification.finalize_ci_evidence import (
    CiContext,
    recheck_moved_head,
)
from cw.stage_verification.finalize_conflict_resolve import (
    resolve_post_push_conflict,
)
from cw.stage_verification.finalize_gates import (
    RESOLVE_PATH,
    FinalizeGateRun,
    gate_scope,
    run_approval_fence,
    run_finalize_quality_gates,
)
from cw.stage_verification.finalize_result import (
    ATTACH_UI_EVIDENCE,
    ATTACH_UI_EVIDENCE_AND_ARM,
    MERGE_CONFLICT_POST_PUSH,
    OPERATOR_UNAVAILABLE,
    UI_EVIDENCE_ON_ARMED_PR,
    FinalizeBlock,
    finalize_shipped,
)
from cw.stage_verification.finalize_review_artifacts import (
    DESCRIPTION_NOT_APPLIED,
    PrTarget,
    run_review_artifacts,
    write_description,
)
from cw.tolerated_paths import tolerated_paths

if TYPE_CHECKING:
    from pathlib import Path

    from cw.codex_finalize._run import Payload, _Run, _State
    from cw.stage_verification.finalize_pr import BoundPr

_log = logging.getLogger(__name__)

#: The stage identifiers the driver's stage events carry.
STAGE_PR_CREATED: Final = StageIdentifier.S4_PR_CREATED.value
STAGE_CI_WAITING: Final = StageIdentifier.S5_CI_WAITING.value
STAGE_DONE: Final = StageIdentifier.DONE.value

#: Appended to a reuse run's ``merge_conflict_post_push`` park (#3542).
_NO_MERGE_NOTE: Final = (
    "no merge attempted: cw resolves only on a run that created the PR or found "
    "its description pending"
)
#: Appended when the CHANGELOG repair refused: no other route merges the base.
_REFUSED_NOTE: Final = "no merge attempted: the CHANGELOG repair refused to merge"


def _context(worktree: Path) -> dict[str, Any]:
    try:
        data = json.loads(
            (worktree / HOOK_CONTEXT_RELATIVE_PATH).read_text(encoding="utf-8")
        )
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _ignore_paths(context: dict[str, Any]) -> list[str]:
    """``merge_gate_ignore_paths`` from the hook context (strings only)."""
    ignore = context.get("merge_gate_ignore_paths")
    return [p for p in ignore if isinstance(p, str)] if isinstance(ignore, list) else []


def _ci_context(run: _Run, state: _State, pr: BoundPr | None = None) -> CiContext:
    """What the CI-evidence consult needs: the base, the head and any bound PR."""
    return CiContext(
        base=run.base_branch,
        pr_number=pr.number if pr is not None else None,
        pr_url=pr.url if pr is not None else None,
        head=state.head,
    )


def _fence(run: _Run, state: _State) -> Payload | None:
    """Step 4.0/4.0b; a park payload, or ``None`` with its friction recorded."""
    outcome = run_approval_fence(
        run.worktree,
        state.stamped(),
        tier=state.facts.tier,
        ticket_id=run.task.ticket_id,
        client_name=run.client.name,
    )
    if outcome.park is not None:
        return outcome.park
    state.friction.extend(outcome.friction)
    return None


def _conflict_pr_info(run: _Run, bound: BoundPr) -> dict[str, object]:
    """The ``pr_info`` a ``merge_conflict_post_push`` park carries once a PR exists."""
    return {
        "number": bound.number,
        "url": bound.url,
        "auto_merge": False,
        "base": run.base_branch,
    }


def _with_conflict_info(
    run: _Run, block: FinalizeBlock, bound: BoundPr
) -> FinalizeBlock:
    if block.reason != MERGE_CONFLICT_POST_PUSH:
        return block
    return replace(block, pr_info=_conflict_pr_info(run, bound))


def _resolve_gates(run: _Run, state: _State, bound: BoundPr) -> FinalizeGateRun:
    """The ``resolve``-path quality gates on the auto-resolve merge."""
    gated = run_finalize_quality_gates(
        run.worktree,
        scope=gate_scope(run.task.ticket_id, run.client.name, run.sid),
        path=RESOLVE_PATH,
        ci=_ci_context(run, state, bound),
        tolerated=tolerated_paths(run.client),
    )
    state.friction.extend(gated.friction)
    return gated


def _resolve(
    run: _Run, state: _State, bound: BoundPr, park: FinalizeBlock
) -> MergeabilityOutcome:
    """Step 4c.5's semantic auto-resolve (#3542), for a run that may resolve."""
    resolved = resolve_post_push_conflict(
        run.worktree,
        park=park,
        base_branch=run.base_branch,
        branch=state.branch,
        head_sha=state.head,
        pr_url=bound.url,
        ignore_paths=_ignore_paths(_context(run.worktree)),
        run_gates=lambda: _resolve_gates(run, state, bound),
    )
    return MergeabilityOutcome(resolved.block, resolved.friction, resolved.head)


def _mergeable(
    run: _Run, state: _State, bound: BoundPr, *, resolve_conflicts: bool
) -> FinalizeBlock | None:
    """Mergeability, the union repair and, with *resolve_conflicts*, the resolve.

    *resolve_conflicts* means this run created the PR, or found its description
    pending and is completing the create (#4604).
    At most one merge: the resolver runs only when the union repair did not
    move HEAD and did not refuse (#3861 amendment), and never on another reuse run.
    A merge made here, by the union repair or the resolver, also spends the
    arm-time union repair (#3939).
    """
    # stays on client.default_branch: the non-default-base gate asks whether the row's
    # base is the repo default itself (the trust root), not where the row merges.
    outcome = check_mergeability_repairing(
        run.worktree,
        bound.url,
        base_branch=run.base_branch,
        default_branch=run.client.default_branch,
        branch=state.branch,
    )
    state.friction.extend(outcome.friction)
    block = outcome.block
    conflicted = block is not None and block.reason == MERGE_CONFLICT_POST_PUSH
    if block is not None and conflicted and outcome.head is None:
        if not resolve_conflicts:
            block = replace(block, details=f"{block.details}; {_NO_MERGE_NOTE}")
        elif outcome.refused:
            note = f"{_REFUSED_NOTE} origin/{run.base_branch}"
            block = replace(block, details=f"{block.details}; {note}")
        else:
            outcome = _resolve(run, state, bound, block)
            state.friction.extend(outcome.friction)
            block = outcome.block
    if outcome.head is not None:
        state.head = outcome.head
        state.conflict_merged = True
    return _with_conflict_info(run, block, bound) if block is not None else None


def _arm_pr(run: _Run, state: _State, bound: BoundPr) -> bool | FinalizeBlock | Payload:
    """The seam check, the adopted draft ``ready`` step and the arm."""
    pr_info: dict[str, object] = {"number": bound.number, "url": bound.url}
    allowed = check_automerge_allowed(run.worktree, pr_info)
    if isinstance(allowed, FinalizeBlock) or not allowed:
        return allowed
    if run.task.branch:
        ready, friction = mark_adopted_ready(
            run.worktree, pr_number=bound.number, pr_info=pr_info
        )
        if ready is not None:
            # The doc's fence: a PR that is not ready is reported unarmed.
            return replace(ready, pr_info={**pr_info, "auto_merge": False})
        state.friction.extend(friction)
    return _arm_repairing(run, state, bound, pr_info)


def _stale_evidence(run: _Run, state: _State, bound: BoundPr) -> FinalizeBlock | None:
    """Head binding (#4539): re-read the skipped gates if HEAD has left them.

    Covers every move before an arm: the pre-arm union merge and an arm-refusal
    repair. Only the reuse path skips a gate; the create path arms on required
    checks alone, which GitHub holds the merge for on any head.
    """
    if not state.ci_skipped or state.head == state.ci_head:
        return None
    block, friction = recheck_moved_head(
        state.ci_script,
        run.worktree,
        _ci_context(run, state, bound),
        state.ci_skipped,
    )
    state.friction.extend(line for line in friction if line not in state.friction)
    if block is None:
        state.ci_head = state.head
    return block


def _arm_repairing(
    run: _Run, state: _State, bound: BoundPr, pr_info: dict[str, object]
) -> bool | FinalizeBlock | Payload:
    """Arm; on an arm-refusal repair, re-fence and re-arm (#3939).

    Each refusal kind is repaired at most once per run (the spent set), so the
    loop ends: every pass returns, or adds a new kind that yields no repair next
    time. The default-branch read below is the same trust-root read
    ``_mergeable`` makes.
    """
    spent = {PR_CONFLICTING_PREFIX} if state.conflict_merged else set[str]()
    while True:
        stale = _stale_evidence(run, state, bound)
        if stale is not None:
            return stale
        result = arm(
            run.worktree, pr_number=bound.number, head_sha=state.head, pr_info=pr_info
        )
        if result.block is None:
            return result.armed
        repair = repair_arm_refusal(
            run.worktree,
            result,
            spent=spent,
            base_branch=run.base_branch,
            # stays on client.default_branch: the union repair asks whether the row's
            # base is the repo default itself (the trust root), not where it merges.
            default_branch=run.client.default_branch,
            branch=state.branch,
        )
        if repair is None:
            return result.block
        spent.add(repair.prefix)
        if repair.block is not None:
            return repair.block
        if repair.head is not None:
            state.head = repair.head
            park = _fence(run, state)
            if park is not None:
                return park
        if repair.friction is not None:
            state.friction.append(repair.friction)


def _arm_or_hold(
    run: _Run, state: _State, bound: BoundPr, *, hold: bool
) -> tuple[bool, tuple[str, ...]] | FinalizeBlock | Payload:
    """The arm decision: ``(armed, extra next_actions)``, or a block or payload.

    A UI-evidence hold never arms. An unarmed held PR still gets the seam
    verdict, so the advice names the arm only where the repo allows auto-merge.
    """
    if not hold:
        armed = _arm_pr(run, state, bound)
        return (armed, ()) if isinstance(armed, bool) else armed
    held = _held_arm_state(run, state, bound)
    if not isinstance(held, bool):
        return held
    if held:
        return True, (ATTACH_UI_EVIDENCE,)
    pr_info: dict[str, object] = {"number": bound.number, "url": bound.url}
    allowed = check_automerge_allowed(run.worktree, pr_info)
    if isinstance(allowed, FinalizeBlock):
        return allowed
    return False, (ATTACH_UI_EVIDENCE_AND_ARM if allowed else ATTACH_UI_EVIDENCE,)


def _held_arm_state(run: _Run, state: _State, bound: BoundPr) -> bool | FinalizeBlock:
    """A UI-evidence hold's arm state: read, never changed (never a disarm).

    The read never changes the PR. ``_arm_or_hold`` runs the seam check for an
    unarmed PR; the claim ``verify_pr_state`` checks must be the PR's real state:
    an already-armed PR (a reuse run whose earlier create armed it) stays armed
    and is reported as it is.
    """
    head = fetch_pr_head(bound.url, cwd=run.worktree)
    if head is None:
        return FinalizeBlock(
            OPERATOR_UNAVAILABLE,
            f"gh pr view {bound.url} could not read the armed state while the "
            "UI-evidence gate holds the arm",
            retry_eligible=True,
        )
    if head.auto_merge_armed:
        state.friction.append(UI_EVIDENCE_ON_ARMED_PR)
    return head.auto_merge_armed


def _pr_target(
    run: _Run, state: _State, bound: BoundPr, scratch: Path, *, created: bool
) -> PrTarget:
    """The PR and the text a PR write works on."""
    return PrTarget(
        worktree=run.worktree,
        scratch=scratch,
        ticket_id=run.task.ticket_id,
        client_name=run.client.name,
        pr_number=bound.number,
        pr_url=bound.url,
        base=run.base_branch,
        # No ``or state.head`` fallback: a head-to-head diff is empty and
        # would let the UI gate fail open (A11). "" is read as unreadable.
        fork_point=state.facts.git["fork_point"],
        # Read after _mergeable, which may have moved the head.
        head_sha=state.head,
        override_section=state.override_section,
        # A create run's placeholder already carries the marker, but its
        # description replaces that body; a reuse run adds it. Neither does
        # when the lane opted in (#3940).
        stamp_monitor_exclusion=not run.review_monitor_opt_in
        and (not created or state.description is not None),
        description=state.description,
    )


def apply_before_park(
    run: _Run, state: _State, bound: BoundPr, scratch: Path, *, created: bool
) -> None:
    """Write the turn's text before a block that skips Step 4d (#4604).

    The block's own reason stands: a failed write is friction and a warning, and
    the body stays marked pending for the requeue.
    """
    if state.description is None:
        return
    written = write_description(_pr_target(run, state, bound, scratch, created=created))
    state.description = None
    state.friction.extend(written.friction)
    if written.block is not None:
        state.friction.append(DESCRIPTION_NOT_APPLIED)
        _log.warning(
            "codex finalize: PR description not applied ticket=%s pr=%s",
            run.task.ticket_id,
            bound.number,
        )


def _review_artifacts(
    run: _Run, state: _State, bound: BoundPr, scratch: Path, *, created: bool
) -> tuple[FinalizeBlock | None, bool]:
    """Step 4d: ``(block, hold the arm)``; its friction is recorded."""
    published = run_review_artifacts(
        _pr_target(run, state, bound, scratch, created=created)
    )
    # Written or not, this run does not write the text a second time.
    state.description = None
    state.friction.extend(published.friction)
    return published.block, published.hold_automerge


def _arm_and_ship(
    run: _Run,
    state: _State,
    bound: BoundPr,
    scratch: Path,
    *,
    created: bool,
    resolve_conflicts: bool,
) -> Payload:
    """Mergeability, Step 4d, the re-fence, the arm and the verification, then ship."""
    block = _mergeable(run, state, bound, resolve_conflicts=resolve_conflicts)
    if block is not None:
        apply_before_park(run, state, bound, scratch, created=created)
        return run.blocked(block, state, STAGE5_POST_CREATE)
    block, hold = _review_artifacts(run, state, bound, scratch, created=created)
    if block is not None:
        return run.blocked(block, state, STAGE5_POST_CREATE)
    park = _fence(run, state)
    if park is not None:
        return {**park, **run.unarmed_extras()}
    decision = _arm_or_hold(run, state, bound, hold=hold)
    if not isinstance(decision, tuple):
        return (
            {**decision, **run.unarmed_extras()}
            if isinstance(decision, dict)
            else run.blocked(decision, state, STAGE5_POST_CREATE)
        )
    armed, extra = decision
    pr_info: dict[str, object] = {"number": bound.number, "url": bound.url}
    blocked, friction = verify_pr_state(
        run.worktree,
        pr_url=bound.url,
        head_sha=state.head,
        armed_claim=armed,
        pr_info=pr_info,
    )
    if blocked is not None:
        return run.blocked(blocked, state, STAGE5_POST_CREATE)
    state.friction.extend(friction)
    return _shipped(run, state, bound, auto_merge=armed, extra_actions=extra)


def _shipped(
    run: _Run,
    state: _State,
    bound: BoundPr,
    *,
    auto_merge: bool,
    extra_actions: tuple[str, ...] = (),
) -> Payload:
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_CI_WAITING,
        prev_stage=STAGE_PR_CREATED,
    )
    run.emit(
        OrchestratorEventType.STAGE_ENTERED, STAGE_DONE, prev_stage=STAGE_CI_WAITING
    )
    return finalize_shipped(
        state.stamped(),
        pr_number=bound.number,
        pr_url=bound.url,
        auto_merge=auto_merge,
        base=run.base_branch,
        extra_actions=extra_actions,
    )
