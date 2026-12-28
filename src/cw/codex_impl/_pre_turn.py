"""The codex IMPL pre-turn steps (split out of :mod:`cw.codex_impl._run`, #4174).

The turn-ready state (:class:`_Pre`, :class:`_Flow`), the plan and branch
guards, the file fence, the rendered-prompt assembly, the clean-start baseline
and the conflict merge. Everything here runs before the one ``codex exec`` turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from cw.bindings_block import reads_through_gh
from cw.branch_git_facts import GitFacts, git_facts
from cw.codex_fix_loop.gates import GateScope, plan_cycle_gates
from cw.codex_impl._resume import bound_operator_comments, resume_note
from cw.dev_queue.next_commands import dev_queue_command
from cw.models.branch import resolve_feature_branch
from cw.plan_copy import PlanCopyRefusedError
from cw.posted_comments import claim_hold, claimed_ids
from cw.pr_hydrate import _resolve_repo_slug
from cw.scope_grants import carry_scope_grants
from cw.stage_verification.baseline import (
    CycleBaseline,
    DirtyStart,
    capture_cycle_baseline,
)
from cw.stage_verification.fence import fix_scope_allowlist
from cw.stage_verification.impl_block import IMPL_FAILED, PLAN_MISSING, ImplBlock
from cw.stage_verification.impl_feedback import (
    MergeOutcome,
    ProbeOutcome,
    merge_default_on_conflict,
    probe_default_branch,
    verify_entry_bindings,
)
from cw.stage_verification.impl_gates import (
    approved_extra,
    check_on_branch,
    check_plan_present,
    dirty_start_block,
    note_plan_identity,
    repair_allowed_files,
)
from cw.stage_verification.impl_merge_adopt import conflict_fingerprints
from cw.stage_verification.impl_plan_pin import read_plan
from cw.stage_verification.impl_resume import Disposition, plan_reentry
from cw.stage_verification.impl_type_gate import PreparePin, pin_prepare
from cw.ticket_snapshot import context_for_client, snapshot_for_stage
from cw.ticket_snapshot._plan import (
    PLAN_RECOVERED_FRICTION,
    plan_identity_unresolved,
    recover_plan,
)
from cw.tolerated_paths import tolerated_paths
from cw.tracker_io import courier_refresher

if TYPE_CHECKING:
    from pathlib import Path

    from cw.codex_fix_loop.gates import GatePlan
    from cw.codex_impl._run import _Run
    from cw.stage_verification.impl_resume import ReentryPlan
    from cw.ticket_snapshot import TicketSnapshot

_CYCLE: Final = 0


@dataclass(frozen=True)
class _Pre:
    """What the pre-turn steps established."""

    plan_text: str | None
    facts: GitFacts
    prompt: str
    merge_commit: str | None
    allowed: frozenset[str]
    approved: frozenset[str]
    friction: list[str]
    resume: ReentryPlan | None = None


@dataclass(frozen=True)
class _Flow:
    """The turn-ready state: baseline, merge, pinned gates and friction.

    ``prepare`` is the default branch's ``tests.prepare``, read before the turn.
    """

    pre: _Pre
    baseline: CycleBaseline
    base: str
    merge: MergeOutcome | None
    gate_plan: GatePlan
    scope: GateScope
    prepare: PreparePin
    tokens: list[str] = field(default_factory=list)
    conflict_before: dict[str, str] = field(default_factory=dict)


def merge_files(flow: _Flow) -> frozenset[str]:
    """The conflict merge's merge-side files, empty when no merge ran."""
    return flow.merge.merge_files if flow.merge is not None else frozenset()


def repo_slug(worktree: Path) -> str | None:
    """The worktree's GitHub ``owner/repo`` slug, ``None`` when it has none.

    The one reader of the slug resolver in this package, so a test patches it in
    one module (``tests/test_codex_run_split.py`` pins that).
    """
    return _resolve_repo_slug(worktree)


def merge_head(flow: _Flow) -> str | None:
    """The default-branch commit this attempt is merging, ``None`` for no merge."""
    if flow.merge is None:
        return None
    if flow.pre.resume is not None and flow.pre.resume.merge is not None:
        return flow.pre.resume.merge.merge_head
    return flow.pre.merge_commit


def fence_allowlist(flow: _Flow, exempt: frozenset[str]) -> frozenset[str] | None:
    """The file fence's allowlist, plus *exempt* (the turn's non-work paths).

    ``None`` for a plan with no manifest entries.
    """
    if flow.pre.plan_text is None:
        return flow.pre.allowed | exempt
    return fix_scope_allowlist(flow.pre.plan_text, flow.pre.approved | exempt)


def _merge_note(files: tuple[str, ...], row_base: str | None) -> str | None:
    """The merge-conflict note; names ``origin/<base>`` only for a based row."""
    if not files:
        return None
    listing = "\n".join(f"- {path}" for path in files)
    target = f"origin/{row_base}" if row_base is not None else "origin's default branch"
    return (
        f"{target} conflicts with this branch in:\n"
        f"{listing}\n"
        "cw has started the merge and left the conflicts in the worktree. "
        "Resolve them (edit the files; do not commit, stage or abort)."
    )


def _guards(run: _Run) -> tuple[str | None, GitFacts] | ImplBlock:
    """The plan and branch guards: ``(plan text, git facts)`` or the block."""
    plan_text = read_plan(run.worktree)
    block = check_plan_present(plan_text, run.task)
    if block is None:
        expected = resolve_feature_branch(run.task.ticket_id, run.client, run.task)
        # stays on client.default_branch: the default-branch refusal is the trust root.
        block = check_on_branch(
            run.worktree,
            expected,
            default_branch=run.client.default_branch,
            base_branch=run.base_branch,
        )
    if block is None:
        block = verify_entry_bindings(run.task, run.worktree)
    if block is not None:
        return block
    return plan_text, git_facts(run.worktree, run.base_branch)


def _allowed_files(
    run: _Run, plan_text: str | None, facts: GitFacts, approved: list[str]
) -> frozenset[str] | ImplBlock | None:
    """The file fence: the plan's manifest, or a no-plan repair's branch files."""
    if plan_text is not None:
        return fix_scope_allowlist(plan_text, approved)
    allowed = repair_allowed_files(
        run.worktree, fork_point=facts["fork_point"], approved=approved
    )
    if allowed is None:
        return ImplBlock(
            IMPL_FAILED,
            "no-plan repair entry has no validated files from the reviewed "
            "branch or an approved scope-drift allowance; cw will not launch "
            "an unbounded repair turn",
        )
    return allowed


def _resume_note(run: _Run, reentry: ReentryPlan | None, facts: GitFacts) -> str | None:
    """The resume section body for a re-entry, else ``None``."""
    if reentry is None:
        return None
    files = repair_allowed_files(
        run.worktree, fork_point=facts["fork_point"], approved=()
    )
    return resume_note(
        reentry,
        facts,
        files or (),
        claimed_ids=claimed_ids(run.task),
        held=reads_through_gh(run.client) and claim_hold(run.task),
    )


def _probe(run: _Run, reentry: ReentryPlan | None) -> ProbeOutcome:
    """The probe that decides this turn's merge.

    Nothing for an adopted merge; the re-entry plan's own when it carries one
    (a second fetch could fail and lose the conflict); else a new one.
    """
    if reentry is not None:
        if reentry.merge is not None:
            return ProbeOutcome()
        if reentry.probe is not None:
            return reentry.probe
    return probe_default_branch(run.worktree, base_branch=run.base_branch)


def _prompt_files(
    allowed: frozenset[str] | None,
    probe: ProbeOutcome,
    reentry: ReentryPlan | None,
) -> frozenset[str] | None:
    """The files the prompt says the turn may change.

    The fence set plus the conflicts the turn is asked to resolve. Only the text
    needs them: the fence already leaves a merge's conflicted files out of the
    turn's edits. ``None`` (no manifest) stays ``None``.
    """
    if allowed is None:
        return None
    if reentry is not None and reentry.merge is not None:
        return allowed | reentry.merge.outcome.conflicted
    return allowed.union(probe.conflicted_files)


def _assemble(
    run: _Run,
    snapshot: TicketSnapshot | None,
    recovered: list[str],
    guarded: tuple[str | None, GitFacts],
    reentry: ReentryPlan | None,
) -> _Pre | ImplBlock:
    """The probe, the scope fence and the rendered prompt for a turn-bound run."""
    plan_text, facts = guarded
    probe = _probe(run, reentry)
    # #3772: the detached driver re-loads the stored row, whose transport the
    # spawn-success stamp cleared, so re-derive it from the verified ledger here
    # (before the gate reads it). No-op outside IMPL or with an empty ledger.
    carry_scope_grants(
        run.task,
        run.client,
        run.worktree,
        repo=_resolve_repo_slug(run.worktree) if run.task.scope_grants else None,
    )
    approved, approval_friction = approved_extra(run.worktree, run.task)
    allowed = _allowed_files(run, plan_text, facts, approved)
    if isinstance(allowed, ImplBlock):
        return allowed
    prompt = run.prompt(
        snapshot,
        plan_text,
        _prompt_files(allowed, probe, reentry),
        _resume_note(run, reentry, facts),
        _merge_note(probe.conflicted_files, run.task.base_branch),
    )
    if isinstance(prompt, ImplBlock):
        return prompt
    friction = [
        *recovered,
        *probe.friction,
        *approval_friction,
        *(reentry.friction if reentry is not None else ()),
    ]
    return _Pre(
        plan_text,
        facts,
        prompt,
        probe.merge_commit,
        allowed or frozenset(),
        frozenset(approved),
        friction,
        reentry,
    )


def _plan_copy_block(run: _Run, exc: PlanCopyRefusedError) -> ImplBlock:
    """The ``plan_missing`` block for a bound plan copy that failed a check."""
    replan = dev_queue_command("requeue", run.task, "--stage", "plan", "--regress")
    return ImplBlock(
        PLAN_MISSING,
        f"{exc}; cw does not fall back to the outbox or ticket comment for this"
        f" row. Re-run planning with: {replan}",
    )


def _prepare(run: _Run, scratch: Path) -> _Pre | ImplBlock:
    """Step 1: refresh, recovery, the guards, the re-entry plan and the prompt."""
    snapshot = snapshot_for_stage(
        run.task,
        run.client,
        run.worktree,
        stage="impl",
        courier=courier_refresher(run.runner),
    )
    # recover_plan itself skips a present plan and an unbound repair entry.
    ctx = context_for_client(run.client, run.worktree, resolve_login=False)
    try:
        source = recover_plan(run.task, run.client, run.worktree, snapshot, ctx)
    except PlanCopyRefusedError as exc:
        return _plan_copy_block(run, exc)
    recovered = [f"{PLAN_RECOVERED_FRICTION}: {source}"] if source else []
    guarded = _guards(run)
    if isinstance(guarded, ImplBlock):
        return note_plan_identity(
            guarded, unresolved=plan_identity_unresolved(snapshot, ctx)
        )
    plan_text, facts = guarded
    reentry = plan_reentry(
        task=run.task,
        worktree=run.worktree,
        base_branch=run.base_branch,
        facts=facts,
        comments=bound_operator_comments(snapshot, ctx),
        scratch=scratch,
    )
    if isinstance(reentry, ImplBlock):
        return reentry
    if reentry is not None and reentry.disposition is Disposition.ADVANCE:
        friction = [*recovered, *reentry.friction]
        return _Pre(
            plan_text, facts, "", None, frozenset(), frozenset(), friction, reentry
        )
    return _assemble(run, snapshot, recovered, guarded, reentry)


def _begin_merge(run: _Run, pre: _Pre) -> MergeOutcome | ImplBlock | None:
    """The adopted merge, else the conflict merge cw starts (a conflicting base)."""
    if pre.resume is not None and pre.resume.merge is not None:
        return pre.resume.merge.outcome
    if pre.merge_commit is None:
        return None
    return merge_default_on_conflict(
        run.worktree, base_branch=run.base_branch, commit=pre.merge_commit
    )


def _start(run: _Run, pre: _Pre) -> _Flow | ImplBlock:
    """Step 2: the clean-start baseline, the merge and the pinned gates."""
    adopted = pre.resume.merge if pre.resume is not None else None
    baseline = capture_cycle_baseline(
        run.worktree,
        tolerated=tolerated_paths(run.client),
        merge_files=adopted.outcome.merge_files if adopted is not None else None,
    )
    if isinstance(baseline, DirtyStart):
        return dirty_start_block(baseline)
    merge = _begin_merge(run, pre)
    if isinstance(merge, ImplBlock):
        return merge
    scope = GateScope(
        ticket_id=run.task.ticket_id,
        client=run.client.name,
        session_id=run.sid,
        cycle=_CYCLE,
    )
    return _Flow(
        pre=pre,
        baseline=baseline,
        base=pre.facts["fork_point"] or baseline.head_sha,
        merge=merge,
        gate_plan=plan_cycle_gates(run.worktree, scope),
        scope=scope,
        # stays on client.default_branch: it is only pin_prepare's fallback.
        # pin_prepare reads origin/HEAD's target first, and
        # origin/<client.default_branch> only when origin/HEAD is unset. That is
        # where detect-gates reads CLAUDE.md, and the branch under test controls
        # neither ref, which matters because tests.prepare runs on the host (#3531).
        prepare=pin_prepare(run.worktree, run.client.default_branch),
        conflict_before=(
            conflict_fingerprints(run.worktree, merge.conflicted)
            if merge is not None
            else {}
        ),
    )
