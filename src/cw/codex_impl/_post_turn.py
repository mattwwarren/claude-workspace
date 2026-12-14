"""The codex IMPL post-turn steps (split out of :mod:`cw.codex_impl._run`, #4174).

What cw does after a parsed, completing turn: gate 1 (empty diff), the file
fence, the growth guard, gate 2 (scope conformance), the quality gates and
gate 4, then cw's one commit and the verified push.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any, Final

from cw._git import git_output
from cw.codex_fix_loop.commit import _git_commit, _staged_paths
from cw.codex_fix_loop.hook_failure import as_hook_failure
from cw.codex_impl._post import finish
from cw.codex_impl._pre_turn import _CYCLE
from cw.codex_impl._result import IMPL_NOT_PUSHED, impl_commit_message
from cw.codex_impl._type_gate import run_type_check_gate
from cw.codex_lane_config import _resolve_codex_fix_loop_growth_guard_enabled
from cw.config import load_effective_config
from cw.plan_files import resolve_review_scope_tier
from cw.stage_verification.baseline import (
    CycleBaseline,
    cycle_touched_paths,
    stage_cycle,
)
from cw.stage_verification.fence import (
    check_fix_fence,
    fix_scope_allowlist,
    staged_set_breach,
)
from cw.stage_verification.growth import check_growth_budget
from cw.stage_verification.impl_block import IMPL_FAILED, ImplBlock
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
from cw.stage_verification.impl_merge_scope import measure_turn_scope
from cw.stage_verification.posted_text import redact_and_cap
from cw.stage_verification.push import push_and_verify_head

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_impl._pre_turn import _Flow
    from cw.codex_impl._run import _Run
    from cw.stage_verification.impl_merge_scope import TurnScope

_STDERR_TAIL_CHARS: Final = 500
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


def _fence_blocks(
    run: _Run, flow: _Flow, touched: set[str], turn: TurnScope
) -> ImplBlock | None:
    """Gate 1 (empty diff), the file fence and the growth guard.

    The fence allows what the conflict merge brought in (``turn.exempt``) and
    holds everything the turn did beyond it to the plan.
    """
    if (run.repair or flow.pre.resume is not None) and not touched:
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
    allowed = fix_scope_allowlist(flow.pre.plan_text, flow.pre.approved)
    if flow.pre.plan_text is None:
        allowed = flow.pre.allowed
    breach = check_fix_fence(
        run.worktree,
        base_branch=run.base_branch,
        allowed_files=None if allowed is None else allowed | turn.exempt,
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
    """Stage, check the staged set, and make cw's one commit (one re-stage retry)."""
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
        return _no_change_block(run)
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
        tail = redact_and_cap(
            (exc.stderr or exc.stdout or "").strip()[-_STDERR_TAIL_CHARS:]
        )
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


def _after_turn(
    run: _Run, flow: _Flow, payload: dict[str, Any], scratch: Path
) -> AutoDevResult:
    """Steps 4-5 for a parsed, schema-valid, completing turn."""
    # First, before the first staging: cw's `git add -A` (reached through
    # cycle_touched_paths) marks every unmerged path resolved, and the turn
    # cannot write the index, so the check is only discriminating until then.
    unresolved = _merge_marker_block(run, flow)
    if unresolved is not None:
        return run.refused(unresolved, flow)
    touched = cycle_touched_paths(run.worktree, flow.baseline)
    turn = measure_turn_scope(
        run.worktree, merge=flow.merge, baseline=flow.baseline, touched=touched
    )
    block = (
        _fence_blocks(run, flow, touched, turn)
        or _gate_blocks(run, flow, touched, turn, scratch)
        or _commit(run, flow, touched)
    )
    if block is not None:
        return run.refused(block, flow)
    # The commit exists, so `blocked` (never `refused`, which would reset it).
    unconcluded = merge_unconcluded_block(run.worktree)
    if unconcluded is not None:
        return run.blocked(unconcluded)
    pushed = _push(run)
    if pushed is not None:
        return run.blocked(pushed)
    return finish(run, flow.pre, flow.tokens, payload)
