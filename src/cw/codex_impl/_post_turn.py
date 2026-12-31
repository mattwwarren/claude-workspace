"""The codex IMPL post-turn steps (split out of :mod:`cw.codex_impl._run`, #4174).

What cw does after a parsed, completing turn: gate 1 (empty diff), the file
fence, the growth guard, gate 2 (scope conformance), the quality gates and
gate 4, then cw's one commit and the verified push.
"""

from __future__ import annotations

import dataclasses
import subprocess
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from cw._git import git_output
from cw.codex_fix_loop.commit import _git_commit, _staged_paths
from cw.codex_fix_loop.hook_failure import as_hook_failure
from cw.codex_impl._gate_repair import run_gate_repair, with_repair_friction
from cw.codex_impl._post import finish
from cw.codex_impl._pre_turn import _CYCLE, fence_allowlist
from cw.codex_impl._result import IMPL_NOT_PUSHED, impl_commit_message
from cw.codex_impl._type_gate import run_type_check_gate
from cw.codex_lane_config import _resolve_codex_fix_loop_growth_guard_enabled
from cw.codex_review import CODEX_FIX_SCOPE_DRIFT
from cw.config import load_effective_config
from cw.plan_files import resolve_review_scope_tier
from cw.stage_verification.baseline import (
    CycleBaseline,
    cycle_touched_paths,
    stage_cycle,
)
from cw.stage_verification.fence import FenceBreach, check_fix_fence, staged_set_breach
from cw.stage_verification.growth import check_growth_budget
from cw.stage_verification.impl_block import IMPL_FAILED, ImplBlock, RefusalKind
from cw.stage_verification.impl_gates import (
    check_empty_diff,
    commit_failure_block,
    fence_block,
    no_plan_sensitive_block,
    repair_allowed_files,
    run_quality_gates,
    run_scope_conformance,
    staged_totals,
)
from cw.stage_verification.impl_merge_adopt import (
    merge_unconcluded_block,
    merge_unresolved_block,
)
from cw.stage_verification.impl_merge_scope import TurnScope, measure_turn_scope
from cw.stage_verification.posted_text import redacted_tail
from cw.stage_verification.push import push_and_verify_head

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_impl._gate_repair import GateRepair
    from cw.codex_impl._pre_turn import _Flow
    from cw.codex_impl._run import _Run

_NO_CHANGE_DETAILS: Final = (
    "repair_turn_made_no_change: the repair turn left the tree unchanged, so "
    "there is nothing to commit; the feedback was not addressed"
)
_RESUME_NO_CHANGE_DETAILS: Final = (
    "resume_turn_made_no_change: the resumed turn left the tree unchanged, so "
    "there is nothing to commit; the existing commits were not advanced"
)


def _growth_block(run: _Run, flow: _Flow) -> ImplBlock | None:
    """The growth guard: repair rows only, governed by the lane switch."""
    config = load_effective_config()
    if not run.repair or not _resolve_codex_fix_loop_growth_guard_enabled(
        run.client, run.task, config
    ):
        return None
    baseline = flow.baseline
    if flow.merge is not None:
        baseline = CycleBaseline(
            baseline.head_sha, flow.merge.growth_tree, baseline.review_artifacts
        )
    breach = check_growth_budget(
        run.worktree,
        baseline,
        open_findings=[],
        budget_lines=config.codex_fix_loop_growth_budget_lines,
        cycle=_CYCLE,
    )
    return fence_block(breach) if breach is not None else None


def _no_change_block(run: _Run) -> ImplBlock:
    """The turn changed nothing: a repair row's wording, else the resume's."""
    details = _NO_CHANGE_DETAILS if run.repair else _RESUME_NO_CHANGE_DETAILS
    return ImplBlock(IMPL_FAILED, details)


def _former_advance(flow: _Flow) -> bool:
    """Whether HEAD was already complete, so a turn may change nothing (#4602)."""
    return flow.pre.resume is not None and flow.pre.resume.former_advance


def _fence_blocks(
    run: _Run, flow: _Flow, touched: set[str], turn: TurnScope
) -> ImplBlock | None:
    """Gate 1 (empty diff), the file fence and the growth guard.

    The fence allows what the conflict merge brought in (``turn.exempt``) and
    holds everything the turn did beyond it to the plan.
    """
    must_change = run.repair or flow.pre.resume is not None
    if must_change and not touched and not _former_advance(flow):
        return _no_change_block(run)
    block = check_empty_diff(run.worktree, flow.base)
    if block is not None:
        return block
    if flow.pre.plan_text is None:
        files, lines = staged_totals(run.worktree, flow.base)
        tier = resolve_review_scope_tier(None, run.task.scope_hint, (files, lines))
        if tier is None:
            return ImplBlock(
                IMPL_FAILED,
                "no-plan repair entry has no resolvable scope tier for its "
                "sensitive-path check",
            )
        # stays on client.default_branch: the sensitive-files registry is the root.
        block = no_plan_sensitive_block(
            run.worktree,
            touched=touched | turn.edited,
            allowed_files=flow.pre.allowed | turn.exempt,
            scope_tier=tier,
            default_branch=run.client.default_branch,
        )
        if block is not None:
            return block
    breach = check_fix_fence(
        run.worktree,
        base_branch=run.base_branch,
        allowed_files=fence_allowlist(flow, turn.exempt),
        finding_files=frozenset(),
        cycle=_CYCLE,
        touched=touched,
        merge_edits=turn.merge_edits,
    )
    if breach is not None:
        return fence_block(breach)
    return _growth_block(run, flow)


def _gate_blocks(
    run: _Run, flow: _Flow, touched: set[str], turn: TurnScope, scratch: Path
) -> ImplBlock | None:
    """Gate 2 (scope conformance), the repo's quality gates, then gate 4.

    Gate 2 is handed the turn's own work (``turn.edited``): what cw's conflict
    merge brought in unchanged, and the conflicted files, are left out. A
    resumed run adds the files of the commits already on the branch.
    """
    scoped = set(turn.edited)
    if flow.pre.resume is not None:
        # The earlier commits are scope-checked too (#3529).
        scoped |= (
            repair_allowed_files(
                run.worktree, fork_point=flow.pre.facts["fork_point"], approved=()
            )
            or frozenset()
        )
    block, friction = run_scope_conformance(
        run.worktree,
        task=run.task,
        plan_text=flow.pre.plan_text,
        touched=scoped,
        scratch=scratch,
    )
    flow.tokens.extend(friction)
    if block is not None:
        return block
    return run_quality_gates(
        flow.gate_plan,
        worktree=run.worktree,
        baseline=flow.baseline,
        scope=flow.scope,
        tokens=flow.tokens,
        touched=touched,
    ) or run_type_check_gate(run, flow, touched)


def _commit(run: _Run, flow: _Flow, touched: set[str]) -> ImplBlock | None:
    """Stage, check the staged set, and make cw's one commit (one re-stage retry).

    A former advance that changed nothing needs no commit: HEAD is the work.
    """
    artifacts = flow.baseline.review_artifacts
    stage_cycle(run.worktree, artifacts)
    staged = _staged_paths(run.worktree)
    # An accepted gate rewrite can change the measured set (#3686); the
    # pre-gate set only bounds it.
    measured = frozenset(cycle_touched_paths(run.worktree, flow.baseline)) & touched
    if staged != measured:
        breach = staged_set_breach(
            measured, staged, _CYCLE, start_head=flow.baseline.head_sha
        )
        return fence_block(breach)
    if not measured:
        return None if _former_advance(flow) else _no_change_block(run)
    message = impl_commit_message(run.task, repair=run.repair)
    try:
        _git_commit(run.worktree, message)
    except subprocess.CalledProcessError:
        # A hook that rewrites files exits non-zero on the run it changes
        # something; re-stage what it rewrote and retry exactly once.
        stage_cycle(run.worktree, artifacts)
        try:
            _git_commit(run.worktree, message)
        except subprocess.CalledProcessError as exc:
            return commit_failure_block(as_hook_failure(run.worktree, exc, _CYCLE))
    return None


def _push(run: _Run) -> ImplBlock | None:
    """Push HEAD and verify origin's tip; ``impl_not_pushed`` on any failure."""
    sha = git_output(["rev-parse", "HEAD"], cwd=run.worktree).strip()
    try:
        push_and_verify_head(run.worktree, sha)
    except subprocess.CalledProcessError as exc:
        tail = redacted_tail(exc.stderr or exc.stdout or "")
        return ImplBlock(
            IMPL_NOT_PUSHED,
            f"the IMPL commit {sha[:12]} was made locally but not pushed "
            f"(git exit {exc.returncode}): {tail}. The local commit remains.",
        )
    return None


def _merge_marker_block(run: _Run, flow: _Flow) -> ImplBlock | None:
    """A conflicted path the turn left unresolved; before anything is staged."""
    if flow.merge is None or not flow.merge.conflicted:
        return None
    return merge_unresolved_block(
        run.worktree, flow.merge.conflicted, flow.conflict_before
    )


def _ceiling_block(
    touched: set[str], ceiling: frozenset[str] | None
) -> ImplBlock | None:
    """A path outside the repair's ceiling: refused before any gate runs."""
    extra = touched - ceiling if ceiling is not None else set()
    if not extra:
        return None
    return fence_block(FenceBreach(CODEX_FIX_SCOPE_DRIFT, tuple(sorted(extra)), "", ""))


def _verify(
    run: _Run, flow: _Flow, scratch: Path, ceiling: frozenset[str] | None
) -> tuple[ImplBlock | None, set[str], TurnScope]:
    """Measure the tree and run every pre-commit check: ``(block, touched, turn)``.

    *ceiling* bounds a repair turn's paths when the plan has no manifest to
    fence it; the first pass passes ``None``. Committing is not part of this:
    ``_after_turn`` commits once, after the last verification.
    """
    # First, before the first staging: cw's `git add -A` (reached through
    # cycle_touched_paths) marks every unmerged path resolved, and the turn is
    # told not to stage (codex's configured sandbox may or may not prevent it,
    # #4253, #4335), so the check is only discriminating until then.
    unresolved = _merge_marker_block(run, flow)
    if unresolved is not None:
        return unresolved, set(), TurnScope(frozenset())
    touched = cycle_touched_paths(run.worktree, flow.baseline)
    turn = measure_turn_scope(
        run.worktree, merge=flow.merge, baseline=flow.baseline, touched=touched
    )
    block = (
        _ceiling_block(touched, ceiling)
        or _fence_blocks(run, flow, touched, turn)
        or _gate_blocks(run, flow, touched, turn, scratch)
    )
    return block, touched, turn


def _recheck(
    run: _Run, flow: _Flow, scratch: Path, ceiling: frozenset[str] | None
) -> tuple[ImplBlock | None, set[str]]:
    """The repair's re-measure: ``_verify`` without the turn scope."""
    block, touched, _ = _verify(run, flow, scratch, ceiling)
    return block, touched


def _deliver(run: _Run, flow: _Flow, payload: dict[str, Any]) -> AutoDevResult:
    """The unconcluded-merge check, the verified push and the stamped result."""
    # The commit exists, so `blocked` (never `refused`, which would reset it).
    unconcluded = merge_unconcluded_block(run.worktree)
    if unconcluded is not None:
        return run.blocked(unconcluded)
    pushed = _push(run)
    if pushed is not None:
        return run.blocked(pushed)
    return finish(run, flow.pre, flow.tokens, payload)


def _refuse(
    run: _Run, flow: _Flow, block: ImplBlock, repair: GateRepair | None
) -> AutoDevResult:
    """Park *block*; a refusal after a repair is ``REPAIR_FAILED`` and says so."""
    if repair is None:
        return run.refused(block, flow)
    failed = dataclasses.replace(block, kind=RefusalKind.REPAIR_FAILED)
    # A repair that moved HEAD is never preserved under a ref (as for the first turn).
    if repair.preserve:
        result = run.refused(failed, flow, repair=repair)
    else:
        result = run.blocked(failed)
    return with_repair_friction(result, repair)


def _after_turn(
    run: _Run, flow: _Flow, payload: dict[str, Any], scratch: Path
) -> AutoDevResult:
    """Steps 4-5 for a parsed, schema-valid, completing turn."""
    block, touched, turn = _verify(run, flow, scratch, None)
    repair = None
    if block is not None:
        repair = run_gate_repair(
            run,
            flow,
            block,
            scratch,
            partial(_recheck, run, flow, scratch),
            turn_touched=frozenset(touched),
            turn_exempt=turn.exempt,
        )
        if repair is not None:
            block, touched = repair.block, set(repair.touched)
    if block is None:
        block = _commit(run, flow, touched)
        if block is not None and repair is not None:
            repair = repair.refused_at_commit(block)
    if block is not None:
        return _refuse(run, flow, block, repair)
    return with_repair_friction(_deliver(run, flow, payload), repair)
