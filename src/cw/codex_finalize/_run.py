"""The codex FINALIZE stage, end to end (#3062, RFC 0018 C3).

:func:`run_finalize_stage_and_complete` is what ``cw codex run --stage
finalize`` runs. Everything happens inside
:func:`cw.codex_stage_completion.run_guarded_stage`, so a stage fault
completes the session as ``unexpected_error`` at ``stage4a_merge_gate`` and
returns the claimed row to PENDING. The ordered flow:

1. The scope tier and the plan source.
2. The must-fix override check, the checked-out-branch guard and the
   Pre-Stage Detector Guard (a MERGED PR ships without gates; CLOSED blocks
   ``pr_already_terminal``), with the live-identity bind on a found PR.
3. Step 4.0 / 4.0b, the fence.
4. Create path: the merge gate, the quality gates, the default-branch probe,
   the ahead-push, the one read-only turn, ``gh pr create`` (its body already
   carries the adjudication copied from the deferred-findings artifact and the
   override, leads with ``Closes #<n>`` for a GitHub-numeric ticket id and, unless
   the lane opted in, carries the review-monitor exclude marker, #3940) and
   the bind. Reuse path: the quality gates and, only when
   overridden, the turn that writes the override section.
5. Mergeability, then Step 4d (``run_review_artifacts``: the review-debt
   re-file, the UI-evidence gate and the one PR-body write of adjudication,
   override and sign-off, then the debt-ticket link; a reuse run also stamps
   the review-monitor exclude marker unless the lane opted in, #3940), the fence again
   (immediately before the arm), the seam check, the arm and the verification.
   A recognised arm refusal is repaired at most once per kind; a pushed repair
   is re-fenced before the re-arm (#3939).
   A UI-evidence hold skips the arm and reads the PR's armed state instead.
6. Stage events, the cw-stamped sentinel through the door, the PR-link post
   and ``session.completed``.

Every subprocess runs before the door, so none runs under ``sessions_lock``
(ADR-0019). Every step is idempotent behind the Detector Guard, so a
requeued or boot-orphaned run reuses its PR (R6).

Step 5's ship tail (:func:`_arm_and_ship` and its helpers) lives in
:mod:`cw.codex_finalize._ship` (#4174); this module keeps the ordered flow.
"""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from cw._git import git_output
from cw.auto_dev_result.schema._vocab import PLAN_MISSING_CONTEXT_BLOCKER_REASON
from cw.backend_mcp_config import declared_server_names
from cw.bindings_block import bindings_block_for
from cw.branch_git_facts import git_facts
from cw.codex_finalize._argv import (
    build_finalize_argv,
    require_finalize_approval_argv,
)
from cw.codex_finalize._post import post_pr_link_comment
from cw.codex_finalize._prompt import (
    FINALIZE_DOCS,
    FINALIZE_TURN_SCHEMA,
    PLAN_RELATIVE,
    read_artifact,
    render_finalize_prompt,
)
from cw.codex_finalize._ship import (
    STAGE_PR_CREATED,
    _arm_and_ship,
    _ci_context,
    _context,
    _fence,
    _ignore_paths,
    _shipped,
    _with_conflict_info,
)
from cw.codex_plan._prompt import command_docs_root, ticket_text_from_snapshot
from cw.codex_review import (
    STAGE4A_MERGE_GATE,
    STAGE4B_PR_CREATE,
    STAGE5_POST_CREATE,
    _classify_turn_failure,
    _codex_scratch_dir,
)
from cw.codex_review_signals import record_event_best_effort
from cw.codex_stage_completion import (
    STAGE_FAULTS,
    complete_session_through_door,
    flush_late_usage,
    run_guarded_stage,
    with_usage_friction,
)
from cw.codex_stage_facts import resolve_plan_source
from cw.codex_usage import NO_USAGE, UsageAccumulator
from cw.contract_manifest import RenderError
from cw.models import CODEX_BACKEND, OrchestratorEventType
from cw.models.bindings import Harness
from cw.models.branch import resolve_base_branch, resolve_feature_branch
from cw.models.enums import StageIdentifier
from cw.posted_comments import claim_hold, claimed_ids
from cw.read_only_guard import FINALIZE_ROLE, ReadOnlyTurnRefusedError, TurnOwner
from cw.review_adjudication import (
    DEFERRED_FINDINGS_RELATIVE_PATH,
    REVIEW_ADJUDICATION_HEADING,
)
from cw.stage_verification.finalize_ci_evidence import (
    DeferredGate,
    awaiting_ci_evidence_block,
    ci_pr_info,
    release_ci_hold,
    release_if_required,
)
from cw.stage_verification.finalize_gates import (
    check_branch,
    gate_scope,
    resolve_tier,
    run_finalize_quality_gates,
    run_must_fix_override,
)
from cw.stage_verification.finalize_merge_gate import run_merge_gate
from cw.stage_verification.finalize_pr import (
    PR_MERGED,
    BoundPr,
    DetectedPr,
    apply_body_section,
    apply_override_section,
    bind_live_pr,
    create_pr_for,
    detect_branch_pr,
    probe_default,
    push_ahead,
)
from cw.stage_verification.finalize_result import (
    PRIOR_PIPELINE_PR_OPEN,
    FinalizeBlock,
    FinalizeFacts,
    FinalizeTurnDocument,
    compose_pr_title,
    finalize_blocked,
    finalize_merge_gate_blocked,
    parse_finalize_turn,
    with_closes_trailer,
    with_review_monitor_exclusion,
)
from cw.stage_verification.finalize_review_artifacts import adjudication_section
from cw.ticket_snapshot import snapshot_for_stage
from cw.ticket_snapshot._refresh import is_github
from cw.tolerated_paths import tolerated_paths
from cw.tracker_io import courier_refresher

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import StageReached
    from cw.codex_runner import CodexRunner, CodexRunResult
    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger(__name__)

#: The stage identifiers the driver's stage events carry.
STAGE_REVIEW_COMPLETE: Final = StageIdentifier.S3_REVIEW_COMPLETE.value

_SCHEMA_NAME: Final = "finalize-schema.json"
_OUTPUT_NAME: Final = "finalize-output.json"
_BODY_NAME: Final = "pr-body.md"

Payload = dict[str, Any]


@dataclass
class _State:
    """What the steps established; ``friction`` accumulates in order."""

    facts: FinalizeFacts
    head: str
    branch: str
    override_json: str | None
    override_section: str | None = None
    friction: list[str] = field(default_factory=list)
    deferred: tuple[DeferredGate, ...] = ()
    ci_script: Path | None = None
    # The gates skipped on CI evidence, and the head that evidence was read at.
    ci_skipped: frozenset[str] = frozenset()
    ci_head: str = ""
    # A pre-arm conflict merge spent the union repair for this run (#3939).
    conflict_merged: bool = False

    def stamped(self) -> FinalizeFacts:
        """The facts with the accumulated friction."""
        return replace(self.facts, friction=list(self.friction))


@dataclass(frozen=True)
class _Run:
    """Everything one FINALIZE run needs; methods are the flow's helpers."""

    runner: CodexRunner
    task: TicketTask
    client: ClientConfig
    worktree: Path
    sid: str
    sess_name: str
    model: str | None
    reasoning_effort: str | None
    usage: UsageAccumulator = NO_USAGE
    # The resolved FINALIZE opt-in (#3940): true keeps the review-monitor
    # exclude marker off the PR body.
    review_monitor_opt_in: bool = False

    # Both codex executors carry this; their _Run classes differ only in harness.
    @property
    def base_branch(self) -> str:
        """The row's merge target: its base, else the client default (S3b)."""
        return resolve_base_branch(self.client, self.task)

    def emit(
        self,
        event_type: OrchestratorEventType,
        stage: str,
        *,
        prev_stage: str,
        error_kind: str | None = None,
    ) -> None:
        """Record one stage event, best-effort: telemetry never changes the result."""
        payload: dict[str, object] = {
            "session_id": self.sid,
            "ticket_id": self.task.ticket_id,
            "client": self.task.client,
            "stage": stage,
            "prev_stage": prev_stage,
        }
        if error_kind is not None:
            payload["error_kind"] = error_kind
        payload["started_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        record_event_best_effort(event_type, payload, self.task.ticket_id)

    def blocked(
        self,
        block: FinalizeBlock,
        state: _State | None,
        stage: StageReached | None = None,
    ) -> Payload:
        """A cw-built blocked exit; emits its one ``stage.errored``."""
        if stage is not None:
            block = replace(block, stage=stage)
        payload = finalize_blocked(
            block,
            ticket_id=self.task.ticket_id,
            worktree=self.worktree,
            facts=state.stamped() if state is not None else None,
        )
        self.emit(
            OrchestratorEventType.STAGE_ERRORED,
            STAGE_PR_CREATED,
            prev_stage=STAGE_REVIEW_COMPLETE,
            error_kind=block.reason,
        )
        return payload

    def turn(self, prompt: str, scratch: Path) -> CodexRunResult:
        """Launch the one read-only FINALIZE turn, with no timeout (ADR-0014).

        The launch runs under the ``codex-finalize`` read-only guard (#4249);
        a refusal propagates as ``ReadOnlyTurnRefusedError``.
        """
        schema = scratch / _SCHEMA_NAME
        schema.write_text(json.dumps(FINALIZE_TURN_SCHEMA), encoding="utf-8")
        argv = build_finalize_argv(
            schema_path=schema,
            output_path=scratch / _OUTPUT_NAME,
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            other_servers=declared_server_names(CODEX_BACKEND) or (),
        )
        require_finalize_approval_argv(argv)
        owner = TurnOwner.for_task(self.task, tolerated=tolerated_paths(self.client))
        guard = owner.guard(self.worktree, FINALIZE_ROLE)
        guard.before()
        try:
            return self.runner.run(self.worktree, argv, None, stdin=prompt)
        finally:
            guard.verify()


def _turn_failure(run: CodexRunResult) -> FinalizeBlock | None:
    """A failed launch: usage limit, model capacity (both retryable) or error.

    Classified by the shared :func:`~cw.codex_review._classify_turn_failure`,
    which carries codex's message into the details (#4171).
    """
    failed = _classify_turn_failure(run, label="FINALIZE")
    if failed is None:
        return None
    return FinalizeBlock(
        failed.reason, failed.details, retry_eligible=failed.retry_eligible
    )


def _branch_facts(state: _State) -> str:
    git = state.facts.git
    commits = "\n".join(f"- {sha}" for sha in git["commits"]) or "- (none)"
    return (
        f"branch: {state.branch}\n"
        f"fork_point: {git['fork_point'] or '(unresolved)'}\n"
        f"head: {state.head}\n"
        f"files changed: {git['files']}\n"
        f"lines changed: {git['lines_actual']}\n"
        f"commits (newest first):\n{commits}"
    )


def _document(
    run: _Run, state: _State, scratch: Path
) -> FinalizeTurnDocument | FinalizeBlock:
    """Render the prompt, run the read-only turn and parse its document."""
    docs_root = command_docs_root(FINALIZE_DOCS)
    if docs_root is None:
        return FinalizeBlock(
            PLAN_MISSING_CONTEXT_BLOCKER_REASON,
            "cw's command-doc tree (packaged cw/data/commands or the cw source "
            "checkout's .claude/commands) is not available",
        )
    # FINALIZE reads the snapshot: a refresh failure keeps the last one, and no
    # usable snapshot means no ticket text, never a block (RFC 0019 T2).
    snapshot = snapshot_for_stage(
        run.task,
        run.client,
        run.worktree,
        stage="finalize",
        courier=courier_refresher(run.runner),
    )
    ticket = (
        ticket_text_from_snapshot(
            snapshot,
            claimed_ids=claimed_ids(run.task),
            held=is_github(run.client) and claim_hold(run.task),
        )
        if snapshot is not None
        else None
    )
    try:
        prompt = render_finalize_prompt(
            ticket_id=run.task.ticket_id,
            docs_root=docs_root,
            worktree=run.worktree,
            ticket=ticket,
            branch_facts=_branch_facts(state),
            override_json=state.override_json,
            bindings_block=bindings_block_for(
                run.client, Harness.CODEX, run.task.ticket_id
            ),
        )
    except RenderError as exc:
        return FinalizeBlock(
            PLAN_MISSING_CONTEXT_BLOCKER_REASON, f"render failed: {exc}"
        )
    try:
        turn = run.turn(prompt, scratch)
    except ReadOnlyTurnRefusedError as exc:
        return FinalizeBlock(exc.reason, exc.details, retry_eligible=False)
    failed = _turn_failure(turn)
    if failed is not None:
        return failed
    return parse_finalize_turn(turn.output_file_content)


def _pr_body(
    doc: FinalizeTurnDocument, state: _State, worktree: Path, *, monitor_opt_in: bool
) -> str:
    """The create-time body: the description, the copied adjudication, the override.

    cw copies the adjudication from the artifact (the model does not write it),
    so every exit after the create, a CI-deferred park included, keeps it.
    Step 4d replaces both sections in place on the PR. Unless the lane opted
    in, the review-monitor exclude marker leads the body (after ``Closes``), so
    it is atomic with ``gh pr create`` (#3940).
    """
    body = doc.pr_body.rstrip()
    section = adjudication_section(worktree / DEFERRED_FINDINGS_RELATIVE_PATH)
    if section:
        body = apply_body_section(body, section, heading=REVIEW_ADJUDICATION_HEADING)
    if state.override_section is not None:
        body = apply_override_section(body, state.override_section)
    if not monitor_opt_in:
        body = with_review_monitor_exclusion(body)
    body = with_closes_trailer(body, state.facts.ticket_id)
    return body.rstrip() + "\n"


# -- paths -------------------------------------------------------------------


def _bind(
    run: _Run, state: _State, number: int, url: str, *, require_head: bool
) -> BoundPr | FinalizeBlock:
    return bind_live_pr(
        run.worktree,
        pr_number=number,
        pr_url=url,
        branch=state.branch,
        head_sha=state.head,
        base=run.base_branch,
        require_head_match=require_head,
    )


def _gates(
    run: _Run, state: _State, path: str, *, pr: BoundPr | None = None
) -> FinalizeBlock | None:
    gated = run_finalize_quality_gates(
        run.worktree,
        scope=gate_scope(run.task.ticket_id, run.client.name, run.sid),
        path=path,
        ci=_ci_context(run, state, pr),
        tolerated=tolerated_paths(run.client),
    )
    state.friction.extend(gated.friction)
    state.deferred = gated.deferred
    state.ci_script = gated.ci_script
    state.ci_skipped = gated.ci_skipped
    state.ci_head = state.head
    return gated.block


def _client_branch_prefix(run: _Run) -> str:
    """The client's branch prefix, read through the resolver (the seam owner).

    The resolver ignores a recorded branch when no row is passed, so the result
    is always ``<prefix>/<ticket>`` and its head segment is the prefix.
    """
    return resolve_feature_branch(run.task.ticket_id, run.client).rsplit("/", 1)[0]


def _create_prelude(run: _Run, state: _State) -> Payload | None:
    """Merge gate, quality gates, the default-branch probe and the ahead-push."""
    context = _context(run.worktree)
    gate = run_merge_gate(
        run.worktree,
        enabled=context.get("merge_gate_enabled") is not False,
        ignore_paths=_ignore_paths(context),
        branch=state.branch,
        branch_prefix=_client_branch_prefix(run),
        fork_point=state.facts.git["fork_point"] or state.head,
        client_name=run.client.name,
        base_branch=run.base_branch,
    )
    state.friction.extend(gate.friction)
    if gate.block is not None:
        return run.blocked(gate.block, state)
    if gate.conflicts:
        run.emit(
            OrchestratorEventType.STAGE_ERRORED,
            STAGE_PR_CREATED,
            prev_stage=STAGE_REVIEW_COMPLETE,
            error_kind=PRIOR_PIPELINE_PR_OPEN,
        )
        return finalize_merge_gate_blocked(
            state.stamped(), details="; ".join(gate.conflicts)
        )
    block = _gates(run, state, "create")
    if block is None:
        block, friction = probe_default(
            run.worktree, base_branch=run.base_branch, pr_exists=False
        )
        state.friction.extend(friction)
    if block is None:
        block = push_ahead(run.worktree, branch=state.branch, head_sha=state.head)
    return run.blocked(block, state, STAGE4B_PR_CREATE) if block is not None else None


def _deferred_park(run: _Run, state: _State, bound: BoundPr) -> FinalizeBlock | None:
    """Settle the gates CI owns on a fresh PR; ``None`` means it may be armed.

    Armed only when GitHub itself holds the merge for every deferred gate: its
    checks are required on the base branch with no bypass (#4539). Anything
    else parks at once; codex never waits for a check.
    """
    ctx = _ci_context(run, state, bound)
    friction = release_if_required(state.ci_script, run.worktree, ctx, state.deferred)
    if friction is None:
        return awaiting_ci_evidence_block("deferred", ctx, deferred=state.deferred)
    state.friction.extend(friction)
    # A hold left by a claude create on this worktree must not strand the arm.
    return release_ci_hold(run.worktree, ci_pr_info(ctx), head=state.head)


def _create(run: _Run, state: _State, scratch: Path) -> Payload:
    """The no-PR path: prelude, the turn, ``gh pr create`` and the bind."""
    stopped = _create_prelude(run, state)
    if stopped is not None:
        return stopped
    doc = _document(run, state, scratch)
    if isinstance(doc, FinalizeBlock):
        return run.blocked(doc, state, STAGE4B_PR_CREATE)
    if state.override_json is not None:
        state.override_section = doc.override_section or state.override_json
    body_file = scratch / _BODY_NAME
    body_file.write_text(
        _pr_body(doc, state, run.worktree, monitor_opt_in=run.review_monitor_opt_in),
        encoding="utf-8",
    )
    created = create_pr_for(
        run.worktree,
        base=run.base_branch,
        branch=state.branch,
        title=compose_pr_title(doc.pr_title, run.task.ticket_id),
        body_file=body_file,
    )
    if isinstance(created, FinalizeBlock):
        return run.blocked(created, state, STAGE4B_PR_CREATE)
    bound = _bind(run, state, created[0], created[1], require_head=True)
    if isinstance(bound, FinalizeBlock):
        return run.blocked(bound, state, STAGE5_POST_CREATE)
    if state.deferred:
        parked = _deferred_park(run, state, bound)
        if parked is not None:
            return run.blocked(parked, state, STAGE5_POST_CREATE)
    return _arm_and_ship(run, state, bound, scratch, created=True)


def _override_turn(run: _Run, state: _State, scratch: Path) -> FinalizeBlock | None:
    """Reuse path, overridden only: the turn that writes the override section.

    Step 4d writes it into the PR body with the other cw-written sections.
    """
    doc = _document(run, state, scratch)
    if isinstance(doc, FinalizeBlock):
        return doc
    state.override_section = doc.override_section or state.override_json
    return None


def _reuse(run: _Run, state: _State, bound: BoundPr, scratch: Path) -> Payload:
    """The OPEN-PR path: gates, probe, override turn, then Step 4d and the arm."""
    block = _gates(run, state, "reuse", pr=bound)
    if block is None:
        block, friction = probe_default(
            run.worktree, base_branch=run.base_branch, pr_exists=True
        )
        state.friction.extend(friction)
        if block is not None:
            block = _with_conflict_info(run, block, bound)
    if block is None and state.override_json is not None:
        block = _override_turn(run, state, scratch)
    if block is None:
        # A hold left by a headless create must not strand this pass's arm.
        block = release_ci_hold(
            run.worktree, ci_pr_info(_ci_context(run, state, bound)), head=state.head
        )
    if block is not None:
        return run.blocked(block, state, STAGE5_POST_CREATE)
    return _arm_and_ship(run, state, bound, scratch, created=False)


def _found(run: _Run, state: _State, found: DetectedPr, scratch: Path) -> Payload:
    """A PR the Detector Guard found: MERGED ships, OPEN is reused."""
    merged = found.state == PR_MERGED
    bound = _bind(run, state, found.number, found.url, require_head=not merged)
    if isinstance(bound, FinalizeBlock):
        return run.blocked(bound, state, STAGE5_POST_CREATE)
    if merged:
        return _shipped(run, state, bound, auto_merge=True)
    park = _fence(run, state)
    if park is not None:
        return park
    return _reuse(run, state, bound, scratch)


# -- the flow ----------------------------------------------------------------


def _prepare(run: _Run) -> _State | Payload:
    """Tier, plan source, override and the branch guard."""
    git = git_facts(run.worktree, run.base_branch)
    tier = resolve_tier(run.task, read_artifact(run.worktree, PLAN_RELATIVE), git)
    if isinstance(tier, FinalizeBlock):
        return run.blocked(tier, None)
    plan_source, plan_friction = resolve_plan_source(run.task, run.worktree)
    facts = FinalizeFacts(run.task.ticket_id, run.worktree, git, tier, plan_source)
    head = git_output(["rev-parse", "HEAD"], cwd=run.worktree).strip()
    branch = resolve_feature_branch(run.task.ticket_id, run.client, run.task)
    state = _State(facts, head, branch, None)
    if plan_friction:
        state.friction.append(plan_friction)
    override = run_must_fix_override(run.worktree, head)
    state.friction.extend(override.friction)
    if override.block is not None:
        return run.blocked(override.block, state)
    state.override_json = override.override_json
    wrong = check_branch(run.worktree, branch)
    return run.blocked(wrong, state) if wrong is not None else state


def _finalize(run: _Run, scratch: Path) -> Payload:
    """The whole flow, returning the payload the door persists."""
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_PR_CREATED,
        prev_stage=STAGE_REVIEW_COMPLETE,
    )
    state = _prepare(run)
    if not isinstance(state, _State):
        return state
    found = detect_branch_pr(run.worktree, state.branch)
    if isinstance(found, FinalizeBlock):
        return run.blocked(found, state)
    if found is not None:
        return _found(run, state, found, scratch)
    park = _fence(run, state)
    if park is not None:
        return park
    return _create(run, state, scratch)


def _execute(run: _Run) -> None:
    """Run the flow, complete through the door, post the link, then complete."""
    scratch = _codex_scratch_dir(uuid.uuid4().hex)
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        payload = _finalize(run, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    payload = with_usage_friction(payload, run.usage)
    try:
        complete_session_through_door(run.sid, payload, usage=run.usage)
    except STAGE_FAULTS:
        # An armed PR must not be stranded by a transient completion failure;
        # the door is idempotent, so one retry either writes or observes it.
        _log.warning(
            "codex finalize: retrying completion session=%s ticket=%s",
            run.sid,
            run.task.ticket_id,
            exc_info=True,
        )
        complete_session_through_door(run.sid, payload, usage=run.usage)
    pr = payload.get("pr")
    if payload.get("status") == "shipped" and isinstance(pr, dict):
        post_pr_link_comment(
            task=run.task,
            client=run.client,
            worktree=run.worktree,
            sid=run.sid,
            pr_url=str(pr.get("url")),
            plan_source=str(payload.get("plan_source")),
        )
    flush_late_usage(run.sid, run.usage)
    record_event_best_effort(
        OrchestratorEventType.SESSION_COMPLETED,
        {
            "session_id": run.sid,
            "ticket_id": run.task.ticket_id,
            "session_name": run.sess_name,
        },
        run.task.ticket_id,
    )


def run_finalize_stage_and_complete(
    *,
    runner: CodexRunner,
    task: TicketTask,
    worktree: Path,
    client: ClientConfig,
    sid: str,
    sess_name: str,
    model: str | None,
    reasoning_effort: str | None,
    usage: UsageAccumulator = NO_USAGE,
    review_monitor_opt_in: bool = False,
) -> None:
    """Run the codex FINALIZE stage for *task* and complete session *sid*.

    *model* and *reasoning_effort* are the FINALIZE stage's resolved
    ``StageExecutorConfig`` values. No sandbox setting exists (#4253) and no
    timeout is read (ADR-0014). *review_monitor_opt_in* is the
    stage's ``pipeline.executors.finalize.review_monitor_opt_in`` (#3940).
    """
    run = _Run(
        runner=runner,
        task=task,
        client=client,
        worktree=worktree,
        sid=sid,
        sess_name=sess_name,
        model=model,
        reasoning_effort=reasoning_effort,
        usage=usage,
        review_monitor_opt_in=review_monitor_opt_in,
    )
    run_guarded_stage(
        client_name=client.name,
        task=task,
        worktree=worktree,
        sid=sid,
        stage_reached=STAGE4A_MERGE_GATE,
        body=lambda: _execute(run),
        usage=usage,
    )


__all__ = ["run_finalize_stage_and_complete"]
