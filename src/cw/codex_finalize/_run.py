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
   the ahead-push, ``gh pr create`` with a placeholder description (its body
   carries the description-pending marker, #4604, the adjudication copied from
   the deferred-findings artifact and the override, leads with ``Closes #<n>``
   for a GitHub-numeric ticket id and, unless the lane opted in, carries the
   review-monitor exclude marker, #3940), the bind and the one turn, which reads
   the ticket, writes the title and description and posts the PR link. Reuse
   path: the quality gates and the turn, only when the description is still
   pending or the run is overridden.
5. Mergeability, then Step 4d (``run_review_artifacts``: the review-debt
   re-file, the UI-evidence gate and the one PR write of title, description,
   adjudication,
   override and sign-off, then the debt-ticket link; a reuse run also stamps
   the review-monitor exclude marker unless the lane opted in, #3940), the fence again
   (immediately before the arm), the seam check, the arm and the verification.
   A recognised arm refusal is repaired at most once per kind; a pushed repair
   is re-fenced before the re-arm (#3939).
   A UI-evidence hold skips the arm and reads the PR's armed state instead.
6. Stage events, the cw-stamped sentinel through the door and
   ``session.completed``.

Every subprocess runs before the door, so none runs under ``sessions_lock``
(ADR-0019). Every step is idempotent behind the Detector Guard, so a
requeued or boot-orphaned run reuses its PR (R6). A run that ends after the
create reports that PR unarmed in ``pr_info``, and its unapplied description
stays marked pending for the requeue (#4604).

Step 5's ship tail (:func:`_arm_and_ship` and its helpers) lives in
:mod:`cw.codex_finalize._ship` (#4174) and step 4's turn (:func:`describe`) in
:mod:`cw.codex_finalize._describe` (#4604); this module keeps the ordered flow.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from cw._git import git_output
from cw.auto_dev_result import AutoDevResult
from cw.branch_git_facts import git_facts
from cw.codex_finalize._argv import require_finalize_approval_argv
from cw.codex_finalize._describe import describe, note_link_not_posted
from cw.codex_finalize._prompt import (
    FINALIZE_AUTHORED_PATHS,
    FINALIZE_TURN_SCHEMA,
    PLAN_RELATIVE,
    read_artifact,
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
    apply_before_park,
)
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import (
    STAGE4A_MERGE_GATE,
    STAGE4B_PR_CREATE,
    STAGE5_POST_CREATE,
    _codex_scratch_dir,
)
from cw.codex_review_signals import record_event_best_effort
from cw.codex_runner import build_codex_exec_argv
from cw.codex_stage_completion import (
    STAGE_FAULTS,
    complete_session_through_door,
    flush_late_usage,
    run_guarded_stage,
    with_usage_friction,
)
from cw.codex_stage_facts import resolve_plan_source
from cw.codex_usage import NO_USAGE, UsageAccumulator
from cw.models import OrchestratorEventType
from cw.models.branch import resolve_base_branch, resolve_feature_branch
from cw.models.enums import StageIdentifier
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
    DESCRIPTION_PENDING_MARKER,
    OPERATOR_UNAVAILABLE,
    PRIOR_PIPELINE_PR_OPEN,
    FinalizeBlock,
    FinalizeFacts,
    compose_pr_title,
    finalize_blocked,
    finalize_merge_gate_blocked,
    has_pending_description,
    with_closes_trailer,
    with_review_monitor_exclusion,
)
from cw.stage_verification.finalize_review_artifacts import (
    PrText,
    adjudication_section,
    read_pr_body_and_head,
)
from cw.tolerated_paths import tolerated_paths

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

#: The placeholder a PR is created with, until the turn's text replaces it (#4604).
_PENDING_NOTE: Final = (
    "Description pending: the codex FINALIZE turn has not written it yet."
)
#: The create title of a branch with no readable commit subject.
_PLACEHOLDER_TITLE: Final = "chore: description pending"
_SCOPED_SUBJECT: Final = re.compile(r"(?:feat|fix)\(")

#: Why a run with no turn did not post the PR link; reported, never a block.
_LINK_UNRECORDED: Final = (
    "there is no record the PR link was posted, and no FINALIZE turn ran to post it"
)
_LINK_MERGED: Final = (
    "the PR link was not posted: the pull request was already merged, so no "
    "FINALIZE turn ran"
)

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
    # The turn's title and description, until a PR write takes them (#4604).
    description: PrText | None = None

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
    # What the turn reported posting; stamped on the result, whatever it is.
    posts: TurnLog = field(default_factory=TurnLog)
    # The ``pr_info`` of a PR this run created or is completing; empty before.
    unarmed: dict[str, object] = field(default_factory=dict)

    # Both codex executors carry this; their _Run classes differ only in harness.
    @property
    def base_branch(self) -> str:
        """The row's merge target: its base, else the client default (S3b)."""
        return resolve_base_branch(self.client, self.task)

    def hold_unarmed(self, number: int, url: str) -> None:
        """From here on, an exit that does not ship reports this PR unarmed (#4604)."""
        self.unarmed.update(
            {"number": number, "url": url, "base": self.base_branch}
            | {"auto_merge": False}
        )

    def unarmed_extras(self) -> dict[str, object]:
        """The payload keys of an exit that does not pass :meth:`blocked`."""
        return {"pr_info": dict(self.unarmed)} if self.unarmed else {}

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
        """A cw-built blocked exit; emits its one ``stage.errored``.

        Once this run holds a PR, ``pr_info`` names it with ``auto_merge`` false
        whatever the block is (#4604 R4), a block after a successful arm included.
        """
        if stage is not None:
            block = replace(block, stage=stage)
        if self.unarmed:
            known = {**self.unarmed, **(block.pr_info or {}), "auto_merge": False}
            block = replace(block, pr_info=known)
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

    def turn(
        self, prompt: str, scratch: Path
    ) -> tuple[CodexRunResult, FinalizeBlock | None]:
        """Launch the one FINALIZE turn, with no timeout (ADR-0014).

        The launch runs under the ``codex-finalize`` read-only guard (#4249),
        which allows only the description files. A write it refuses comes back as
        a block beside the result, whose post report still counts (#4604); a
        refusal with no result raises ``ReadOnlyTurnRefusedError``.
        """
        schema = scratch / _SCHEMA_NAME
        schema.write_text(json.dumps(FINALIZE_TURN_SCHEMA), encoding="utf-8")
        argv = build_codex_exec_argv(
            schema_path=schema,
            output_path=scratch / _OUTPUT_NAME,
            model=self.model,
            reasoning_effort=self.reasoning_effort,
        )
        require_finalize_approval_argv(argv)
        owner = TurnOwner.for_task(self.task, tolerated=tolerated_paths(self.client))
        guard = owner.guard(
            self.worktree, FINALIZE_ROLE, authored=FINALIZE_AUTHORED_PATHS
        )
        guard.before()
        result: CodexRunResult | None = None
        try:
            try:
                result = self.runner.run(self.worktree, argv, None, stdin=prompt)
            finally:
                guard.verify()
        except ReadOnlyTurnRefusedError as exc:
            if result is None:
                raise
            return result, FinalizeBlock(exc.reason, exc.details, retry_eligible=False)
        return result, None


def _pr_body(state: _State, worktree: Path, *, monitor_opt_in: bool) -> str:
    """The create-time body: the pending marker, the adjudication, the override.

    Step 4d replaces the marker and its note with the turn's description (#4604).
    cw copies the adjudication from the artifact (the model does not write it),
    so every exit after the create, a CI-deferred park included, keeps it.
    Step 4d replaces both sections in place on the PR. Unless the lane opted
    in, the review-monitor exclude marker leads the body (after ``Closes``), so
    it is atomic with ``gh pr create`` (#3940).
    """
    body = f"{DESCRIPTION_PENDING_MARKER}\n{_PENDING_NOTE}"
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


def _create_title(run: _Run, state: _State) -> str:
    """The title ``gh pr create`` gets, before the turn writes the real one (#4604).

    The first scoped ``feat(``/``fix(`` subject on the branch, else the first
    subject: a title check that runs only on ``opened`` sees this one.
    """
    fork_point = state.facts.git["fork_point"]
    subjects: list[str] = []
    if fork_point:
        log = ["log", "--reverse", "--no-merges", "--format=%s"]
        subjects = git_output(
            [*log, f"{fork_point}..{state.head}"], cwd=run.worktree
        ).splitlines()
    scoped = (s for s in subjects if _SCOPED_SUBJECT.match(s))
    first = next(scoped, subjects[0] if subjects else _PLACEHOLDER_TITLE)
    return compose_pr_title(first, run.task.ticket_id)


def _create(run: _Run, state: _State, scratch: Path) -> Payload:
    """The no-PR path: prelude, ``gh pr create``, the bind and the turn."""
    stopped = _create_prelude(run, state)
    if stopped is not None:
        return stopped
    # The turn has not run: the placeholder carries the override as recorded.
    state.override_section = state.override_json
    body_file = scratch / _BODY_NAME
    body_file.write_text(
        _pr_body(state, run.worktree, monitor_opt_in=run.review_monitor_opt_in),
        encoding="utf-8",
    )
    created = create_pr_for(
        run.worktree,
        base=run.base_branch,
        branch=state.branch,
        title=_create_title(run, state),
        body_file=body_file,
    )
    if isinstance(created, FinalizeBlock):
        return run.blocked(created, state, STAGE4B_PR_CREATE)
    run.hold_unarmed(*created)
    bound = _bind(run, state, created[0], created[1], require_head=True)
    if isinstance(bound, FinalizeBlock):
        return run.blocked(bound, state, STAGE5_POST_CREATE)
    block = describe(run, state, bound, scratch, apply_text=True)
    if block is None and state.deferred:
        block = _deferred_park(run, state, bound)
        if block is not None:
            apply_before_park(run, state, bound, scratch, created=True)
    if block is not None:
        return run.blocked(block, state, STAGE5_POST_CREATE)
    return _arm_and_ship(
        run, state, bound, scratch, created=True, resolve_conflicts=True
    )


def _describe_reused(
    run: _Run, state: _State, bound: BoundPr, scratch: Path
) -> tuple[bool, FinalizeBlock | None]:
    """The reuse path's probe and turn: ``(description was pending, block)``.

    A pending description means an earlier run created the PR and its turn did not
    finish, so this run completes the create: a base conflict is left to the
    mergeability step, which may resolve it. Otherwise the PR's text is not cw's,
    and only an overridden run has a turn.
    """
    current, _head = read_pr_body_and_head(bound.url, cwd=run.worktree)
    if current is None:
        return False, FinalizeBlock(
            OPERATOR_UNAVAILABLE,
            "could not read the PR body, so cw cannot tell whether its description "
            "is pending",
            retry_eligible=True,
        )
    pending = has_pending_description(current)
    if pending:
        run.hold_unarmed(bound.number, bound.url)
    else:
        block, friction = probe_default(
            run.worktree, base_branch=run.base_branch, pr_exists=True
        )
        state.friction.extend(friction)
        if block is not None:
            return False, _with_conflict_info(run, block, bound)
    if pending or state.override_json is not None:
        return pending, describe(run, state, bound, scratch, apply_text=pending)
    note_link_not_posted(run, bound, _LINK_UNRECORDED)
    return False, None


def _reuse(run: _Run, state: _State, bound: BoundPr, scratch: Path) -> Payload:
    """The OPEN-PR path: gates, probe or turn, then Step 4d and the arm."""
    pending = False
    block = _gates(run, state, "reuse", pr=bound)
    if block is None:
        pending, block = _describe_reused(run, state, bound, scratch)
    if block is None:
        # A hold left by a headless create must not strand this pass's arm.
        block = release_ci_hold(
            run.worktree, ci_pr_info(_ci_context(run, state, bound)), head=state.head
        )
        if block is not None:
            apply_before_park(run, state, bound, scratch, created=False)
    if block is not None:
        return run.blocked(block, state, STAGE5_POST_CREATE)
    return _arm_and_ship(
        run, state, bound, scratch, created=False, resolve_conflicts=pending
    )


def _found(run: _Run, state: _State, found: DetectedPr, scratch: Path) -> Payload:
    """A PR the Detector Guard found: MERGED ships, OPEN is reused."""
    merged = found.state == PR_MERGED
    bound = _bind(run, state, found.number, found.url, require_head=not merged)
    if isinstance(bound, FinalizeBlock):
        return run.blocked(bound, state, STAGE5_POST_CREATE)
    if merged:
        note_link_not_posted(run, bound, _LINK_MERGED)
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


def _stamped(run: _Run, payload: Payload) -> Payload:
    """*payload* with the turn's post report (``pr_info`` is not a result field)."""
    rest = {key: value for key, value in payload.items() if key != "pr_info"}
    result = run.posts.stamp(AutoDevResult.model_validate(rest))
    kept = {"pr_info": payload["pr_info"]} if "pr_info" in payload else {}
    return {**result.model_dump(mode="json"), **kept}


def _execute(run: _Run) -> None:
    """Run the flow, complete through the door, then report the completion."""
    scratch = _codex_scratch_dir(uuid.uuid4().hex)
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        payload = _finalize(run, scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    payload = with_usage_friction(_stamped(run, payload), run.usage)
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
        decorate=run.posts.stamp,
        extras=run.unarmed_extras,
    )


__all__ = ["run_finalize_stage_and_complete"]
