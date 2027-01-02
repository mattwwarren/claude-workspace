"""One repo review engine pass on a codex review lane (RFC 0018 A4, #3216).

The in-process codex version of ``auto-dev-review.md`` Step 3a.5. Each pass
reviews the pinned head, reusing compatible prior state for a delta (#3727):

1. capture HEAD and resolve the loop's diff base (R19);
2. materialize the default-branch skill and read its ``cw-engine.json``;
3. with a manifest, run one ``codex exec`` per manifest role through the shared
   pass (``_prepare_review_pass`` with the engine roster, ``run_prepared_roles``),
   then the read-only aggregation turn, which writes the summary; with no
   manifest (#4332, RFC 0025 A1), run the skill inside a REVIEW session
   that reads the ticket and posts the validated result;
4. validate the summary through the shared core and synthesize the verdict
   from the one ``Repo Review Engine`` document.

Failures return a blocked result. Only a prompt that
cannot fit propagates, as :class:`~cw.codex_review.ReviewInputTooLargeError`,
to the fix loop's ``review_pass`` wrapper, which owns that park.
"""

from __future__ import annotations

import logging
import subprocess
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, NamedTuple

from cw.auto_dev_result import REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON
from cw.auto_dev_result.schema._vocab import (
    AGENT_BLOCK_BLOCKER_REASON,
    PLAN_MISSING_CONTEXT_BLOCKER_REASON,
)
from cw.codex_review._const import (
    _TRANSIENT_FAILURE_REASONS,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_USAGE_LIMIT,
)
from cw.codex_review._context import EngineRoster, _prepare_review_pass
from cw.codex_review._diff import _capture_head_sha
from cw.codex_review._engine_aggregate import run_codex_aggregator
from cw.codex_review._engine_completion import run_completion_check
from cw.codex_review._engine_turn import (
    EngineTurnReport,
    _turn_failure,
    run_codex_engine_turn,
)
from cw.codex_review._role_persist import StreamKeepingRunner, persist_turn_stream
from cw.codex_review._roles import _parse_codex_output, stream_failure_category
from cw.codex_review._session_round import _check_snapshot, _clean
from cw.codex_review._shard_run import ShardedRun
from cw.codex_review._verdict import (
    make_codex_blocked,
    synthesize_codex_review_result,
)
from cw.codex_review.core import run_prepared_roles
from cw.codex_runner import relabeled
from cw.exceptions import CwError
from cw.models import CODEX_BACKEND
from cw.models.engine_round import summary_sha256
from cw.models.usage import UsageStage
from cw.plan_review._post_report import PostReportFields
from cw.posted_comments import union_posted_comments
from cw.read_only_guard import (
    AGGREGATOR_ROLE,
    ENGINE_TURN_ROLE,
    READ_ONLY_ROLE_WROTE,
    ReadOnlyTurnRefusedError,
    TurnOwner,
)
from cw.review_convergence import resolve_loop_diff_base
from cw.review_engine.constants import (
    CAUSE_DEFAULT_BRANCH_UNRESOLVED,
    CAUSE_MATERIALIZE_FAILED,
    COMPLETION_REASON_CHECK_UNVERIFIABLE,
    ENGINE_MANIFEST_FILENAME,
    ENGINE_ROLE_PREAMBLE,
    FRICTION,
    ROLE_REASON_FAILED_DOCUMENT,
    ROLE_REASON_UNREVIEWED_SHARD,
    EngineRoundFailure,
    engine_refusal_details,
)
from cw.review_engine.manifest_source import (
    ManifestRead,
    ManifestStatus,
    read_manifest_file,
)
from cw.review_engine.materialize import (
    EnginePreconditionError,
    MaterializeError,
    engine_paths,
    materialize_skill,
)
from cw.review_engine.prior import render_delta_instructions, round_input_path
from cw.review_engine.validate import (
    SummaryFailure,
    ValidatedSummary,
    engine_precheck,
    validate_engine_summary,
)
from cw.ticket_snapshot import DEFAULT_SNAPSHOT_CONTEXT, ingest_pending

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_review._context import _ReviewPassInputs
    from cw.codex_review._session_round import SessionRound
    from cw.codex_runner import CodexRunner
    from cw.executor_diagnostics import ExecutorFailureCategory
    from cw.models import TicketTask
    from cw.models.engine_round import EngineRoundInput
    from cw.review_engine.context import EngineContext
    from cw.review_engine.skill import ResolvedSkill
    from cw.review_engine_manifest_io import LoadedEngineManifest
    from cw.review_findings import Finding, ReviewVerdict
    from cw.ticket_snapshot import SnapshotContext

_log = logging.getLogger(__name__)

_UNREVIEWED_SHARD_ROLE = "*"


@dataclass
class EngineRoundSpec:
    """The engine a codex lane runs, built in-process at the run's start."""

    context: Final[EngineContext]
    mode: Literal["skill", "roles"]


class EnginePassOutcome(NamedTuple):
    """One pass's result and verdict; ``prepared`` is None before the prepare."""

    result: AutoDevResult
    verdict: ReviewVerdict | None
    prepared: _ReviewPassInputs | None


@dataclass(frozen=True)
class EnginePassInputs:
    """Everything one pass forwards to the shared review primitives."""

    runner: CodexRunner
    task: TicketTask
    worktree: Path
    # The merge target the diff and scope measurement use (RFC 0020 S3a).
    base_branch: str
    # The trust root: review configuration is read from it (S3b, #3840). The
    # engine spec and manifest stay on it too, so a based row runs the default
    # branch's engine.
    config_branch: str
    model: str | None
    reasoning_effort: str | None
    wall_clock_budget_seconds: int | None
    session_id: str
    fix_loop_enabled: bool
    prior_open_findings: list[Finding] | None
    claim_tier_enabled: bool
    disposition_drift_check_enabled: bool
    settled_suppression: Callable[[ReviewVerdict], ReviewVerdict] | None
    max_prompt_chars: int | None
    session_round: SessionRound | None = None
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT
    # The fix loop's tolerated paths (#3693), filtered by every role's and the
    # aggregator's read-only guard (#4249).
    tolerated: frozenset[str] = frozenset()

    @property
    def owner(self) -> TurnOwner:
        """The read-only guard identity for every turn in this pass (#4249)."""
        return TurnOwner.for_task(self.task, tolerated=self.tolerated)


@dataclass(frozen=True)
class _Failure:
    """A pass that stopped early, with its blocked result."""

    result: AutoDevResult


class _Loaded(NamedTuple):
    head: str
    round_id: str
    summary_path: Path
    #: ``None`` for a skill with no manifest, which runs the one-turn round (#4332).
    manifest: LoadedEngineManifest | None
    #: The default-branch commit and skill the manifest was read from (#3885).
    commit: str
    skill: ResolvedSkill
    #: The materialized ``SKILL.md`` and the args line the one-turn prompt carries.
    skill_md: Path
    args_line: str
    setup: EngineRoundInput | None = None


def engine_unresolvable_blocked(
    *, ticket_id: str, worktree: Path, skill: str, cause: str
) -> AutoDevResult:
    """The retryable ``agent_block`` for an engine skill cw cannot resolve.

    The one builder behind lane start (``engine_round_spec``) and round time,
    so the two cannot drift (#3438).
    """
    reason = EngineRoundFailure.ENGINE_UNRESOLVABLE
    return make_codex_blocked(
        ticket_id=ticket_id,
        worktree=worktree,
        reason=AGENT_BLOCK_BLOCKER_REASON,
        details=FRICTION[reason].format(skill=skill, cause=cause),
        retry_eligible=True,
    )


def manifest_refusal_blocked(
    *, ticket_id: str, worktree: Path, read: ManifestRead
) -> AutoDevResult:
    """The non-retryable refusal for a manifest *read* that did not load.

    The one builder behind lane start and round time, so an invalid
    ``cw-engine.json`` gives byte-identical details at both (#3445). An absent
    one is not refused since #4332: it runs the one-turn round.
    """
    return make_codex_blocked(
        ticket_id=ticket_id,
        worktree=worktree,
        reason=REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON,
        details=engine_refusal_details(CODEX_BACKEND, read.cause, read.detail),
        retry_eligible=False,
    )


def _blocked(
    inputs: EnginePassInputs, cycle: int, result: AutoDevResult, failure: str
) -> _Failure:
    """Log the pass's one failure warning and wrap its blocked *result*."""
    _log.warning(
        "codex engine round failed: ticket=%s cycle=%d failure=%s",
        inputs.task.ticket_id,
        cycle,
        failure,
    )
    return _Failure(result)


def _agent_block(
    inputs: EnginePassInputs,
    cycle: int,
    reason: EngineRoundFailure,
    detail: str,
    *,
    failure_reason: str | None = None,
    also_retryable: frozenset[EngineRoundFailure] = frozenset(),
) -> _Failure:
    result = make_codex_blocked(
        ticket_id=inputs.task.ticket_id,
        worktree=inputs.worktree,
        reason=AGENT_BLOCK_BLOCKER_REASON,
        details=detail,
        retry_eligible=(
            reason
            in {
                EngineRoundFailure.ENGINE_SUMMARY_INVALID,
                EngineRoundFailure.ENGINE_COVERAGE_INCOMPLETE,
                EngineRoundFailure.ENGINE_HEAD_MISMATCH,
                EngineRoundFailure.ENGINE_UNRESOLVABLE,
                *also_retryable,
            }
            or failure_reason in _TRANSIENT_FAILURE_REASONS
        ),
    )
    return _blocked(inputs, cycle, result, reason.value)


def _unresolvable(
    inputs: EnginePassInputs, cycle: int, skill: str, cause: str
) -> _Failure:
    result = engine_unresolvable_blocked(
        ticket_id=inputs.task.ticket_id,
        worktree=inputs.worktree,
        skill=skill,
        cause=cause,
    )
    return _blocked(inputs, cycle, result, EngineRoundFailure.ENGINE_UNRESOLVABLE.value)


def _park(
    inputs: EnginePassInputs,
    cycle: int,
    reason: str,
    details: str,
    *,
    retry_eligible: bool = False,
) -> _Failure:
    result = make_codex_blocked(
        ticket_id=inputs.task.ticket_id,
        worktree=inputs.worktree,
        reason=reason,
        details=details,
        retry_eligible=retry_eligible,
    )
    return _blocked(inputs, cycle, result, reason)


def _usage_limit_park(
    inputs: EnginePassInputs, cycle: int, role: str, message: str
) -> _Failure:
    """Park a round whose *role* turn hit the codex usage limit (#4171).

    The round blocks under ``codex_usage_limit``, retryable, not as an
    ``agent_block``: dispatch requeues it behind the host-wide codex hold.
    """
    details = f"{role} ({CODEX_USAGE_LIMIT}) {message}".rstrip()
    return _park(inputs, cycle, CODEX_USAGE_LIMIT, details, retry_eligible=True)


def _turn_usage_limit(
    inputs: EnginePassInputs, cycle: int, role: str, failure: SummaryFailure | None
) -> _Failure | None:
    """The usage-limit park for a failed engine turn, or ``None`` for any other."""
    if failure is None or failure.failure_reason != CODEX_USAGE_LIMIT:
        return None
    message = failure.detail.partition(CODEX_USAGE_LIMIT)[2].strip()
    return _usage_limit_park(inputs, cycle, role, message)


def _diff_base(
    spec: EngineRoundSpec, inputs: EnginePassInputs, cycle: int
) -> _Failure | str:
    """The loop's diff base (R19), or a retryable unresolvable block."""
    try:
        return resolve_loop_diff_base(inputs.worktree, inputs.base_branch)
    except CwError:
        return _unresolvable(
            inputs, cycle, spec.context.skill, CAUSE_DEFAULT_BRANCH_UNRESOLVED
        )


def _materialize_roster(
    spec: EngineRoundSpec,
    inputs: EnginePassInputs,
    cycle: int,
    round_id: str,
    diff_base: str,
) -> _Loaded | _Failure:
    """Copy the default-branch skill into the round dir and load its manifest."""
    context = spec.context
    head = _capture_head_sha(inputs.worktree)
    try:
        materialized = materialize_skill(
            inputs.worktree,
            round_id=round_id,
            expect_head=head,
            context=context,
            diff_base=diff_base,
            backend=CODEX_BACKEND,
        )
    except MaterializeError as exc:
        return _unresolvable(inputs, cycle, context.skill, exc.cause)
    except EnginePreconditionError:
        return _unresolvable(inputs, cycle, context.skill, CAUSE_MATERIALIZE_FAILED)
    read = read_manifest_file(
        Path(materialized.skill_dir) / ENGINE_MANIFEST_FILENAME, context.skill
    )
    if read.status is ManifestStatus.INVALID:
        result = manifest_refusal_blocked(
            ticket_id=inputs.task.ticket_id, worktree=inputs.worktree, read=read
        )
        return _blocked(
            inputs, cycle, result, REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON
        )
    return _Loaded(
        head=head,
        round_id=round_id,
        summary_path=materialized.summary_path,
        manifest=read.loaded,
        commit=materialized.commit,
        skill=materialized.skill,
        skill_md=materialized.skill_md,
        args_line=materialized.args_line,
        setup=materialized.round_input,
    )


def _run_completion(
    inputs: EnginePassInputs,
    cycle: int,
    loaded: _Loaded,
    manifest: LoadedEngineManifest,
) -> _Failure | None:
    """Run the manifest's completion check; None when none is declared or it passes.

    A key-less engine returns before anything runs, so it stays byte-identical
    to the pre-#3885 pass (R2).
    """
    check = manifest.manifest.completion_check
    if check is None:
        return None
    failure = run_completion_check(
        inputs.worktree,
        commit=loaded.commit,
        resolved=loaded.skill,
        head=loaded.head,
        round_id=loaded.round_id,
        round_dir=engine_paths(inputs.worktree, loaded.round_id).round_dir,
        timeout=check.timeout_seconds,
        checker_path=check.path,
        roles=[role.id for role in manifest.manifest.roles],
    )
    if failure is None:
        return None
    return _agent_block(inputs, cycle, failure.reason, failure.detail)


def _delta_instructions(loaded: _Loaded) -> str:
    path = round_input_path(loaded.summary_path.parent)
    rendered = render_delta_instructions(path, loaded.setup)
    return f"\n\n{rendered}" if rendered else ""


def _engine_roster(loaded: _Loaded) -> EngineRoster:
    """The manifest roles, each spec prefixed with the role preamble (Choice A).

    Empty with no manifest (#4332): the one-turn round runs no role.
    """
    if loaded.manifest is None:
        return EngineRoster(())
    return EngineRoster(
        tuple(
            (role, f"{ENGINE_ROLE_PREAMBLE}\n\n{text}{_delta_instructions(loaded)}")
            for role, text in loaded.manifest.agent_specs.items()
        )
    )


def _role_failure(run: ShardedRun) -> tuple[str, str] | None:
    """``(role, reason)`` of the first role failure in *run*, if any (R17)."""
    if run.failures:
        failure = run.failures[0]
        return failure.role, failure.reason
    for document in run.documents:
        if document.status == "failed":
            return document.reviewer_role, ROLE_REASON_FAILED_DOCUMENT
    if any(not shard.reviewed for shard in run.coverage):
        return _UNREVIEWED_SHARD_ROLE, ROLE_REASON_UNREVIEWED_SHARD
    return None


def _run_roles(
    inputs: EnginePassInputs, cycle: int, prepared: _ReviewPassInputs
) -> ShardedRun | _Failure:
    """Run every manifest role; any failure skips the aggregator."""
    run = run_prepared_roles(
        prepared,
        runner=inputs.runner,
        worktree=inputs.worktree,
        model=inputs.model,
        reasoning_effort=inputs.reasoning_effort,
        wall_clock_budget_seconds=inputs.wall_clock_budget_seconds,
        session_id=inputs.session_id,
        max_prompt_chars=inputs.max_prompt_chars,
        owner=inputs.owner,
        keep_stream=True,
    )
    refused = next((f for f in run.failures if f.reason == READ_ONLY_ROLE_WROTE), None)
    if refused is not None:
        return _park(inputs, cycle, READ_ONLY_ROLE_WROTE, refused.detail)
    limited = next((f for f in run.failures if f.reason == CODEX_USAGE_LIMIT), None)
    if limited is not None:
        return _usage_limit_park(inputs, cycle, limited.role, limited.detail)
    failed = _role_failure(run)
    if failed is None:
        return run
    reason = EngineRoundFailure.ENGINE_ROLE_FAILED
    detail = FRICTION[reason].format(role=failed[0], reason=failed[1])
    if run.failures and run.failures[0].detail:
        detail = f"{detail} {run.failures[0].detail}"
    return _agent_block(inputs, cycle, reason, detail, failure_reason=failed[1])


def _checked_summary(
    spec: EngineRoundSpec,
    inputs: EnginePassInputs,
    cycle: int,
    loaded: _Loaded,
    failure: SummaryFailure | None,
    *,
    also_retryable: frozenset[EngineRoundFailure] = frozenset(),
) -> ValidatedSummary | _Failure:
    """The checks both turn paths share, applied to the summary file.

    A turn *failure* wins, then the worktree precheck, then the summary
    validation, so the one-turn round and the aggregation turn report the same
    reasons the same way. *also_retryable* adds failure kinds a path makes
    retry-eligible.
    """
    if failure is not None:
        outcome: SummaryFailure | ValidatedSummary = failure
    else:
        precheck = engine_precheck(inputs.worktree, loaded.head)
        outcome = precheck or validate_engine_summary(
            loaded.summary_path,
            expect_head=loaded.head,
            skill=spec.context.skill,
            setup=loaded.setup,
        )
    if isinstance(outcome, SummaryFailure):
        return _agent_block(
            inputs,
            cycle,
            outcome.reason,
            outcome.detail,
            failure_reason=outcome.failure_reason,
            also_retryable=also_retryable,
        )
    return outcome


def _keeping_stream[T](
    outcome: T | _Failure,
    inputs: EnginePassInputs,
    role: str,
    runner: StreamKeepingRunner,
    *,
    refused: bool = False,
    category: ExecutorFailureCategory | None = None,
) -> T | _Failure:
    """*outcome*, after a failed turn's event stream was persisted (#4603).

    The blocker details do not change: the bundle path is logged. *refused* is a
    read-only guard refusal, whose turn itself may have exited cleanly.
    """
    if isinstance(outcome, _Failure) and runner.kept is not None:
        persist_turn_stream(
            session_id=inputs.session_id,
            role=role,
            category="runtime_error"
            if refused
            else category or stream_failure_category(runner.kept.result),
            turn=runner.kept,
        )
    return outcome


def _run_aggregation(
    spec: EngineRoundSpec,
    inputs: EnginePassInputs,
    cycle: int,
    loaded: _Loaded,
    manifest: LoadedEngineManifest,
    run: ShardedRun,
) -> ValidatedSummary | _Failure:
    """The aggregation turn, then the shared precheck and summary checks.

    A read-only guard refusal of the aggregation turn (#4249) parks the round,
    non-retryable, with the guard's reason and details. A usage limit (#4171)
    parks it retryable as ``codex_usage_limit``.
    """
    runner = StreamKeepingRunner(relabeled(inputs.runner, UsageStage.ENGINE_AGGREGATE))
    try:
        failure: SummaryFailure | None = run_codex_aggregator(
            runner=runner,
            worktree=inputs.worktree,
            head_sha=loaded.head,
            aggregation_prompt=manifest.aggregation_prompt
            + _delta_instructions(loaded),
            role_documents=[
                (doc.reviewer_role, doc.model_dump_json()) for doc in run.documents
            ],
            summary_path=loaded.summary_path,
            model=inputs.model,
            reasoning_effort=inputs.reasoning_effort,
            timeout_seconds=inputs.wall_clock_budget_seconds,
            max_prompt_chars=inputs.max_prompt_chars,
            owner=inputs.owner,
        )
    except ReadOnlyTurnRefusedError as exc:
        parked = _park(inputs, cycle, exc.reason, exc.details)
        return _keeping_stream(parked, inputs, AGGREGATOR_ROLE, runner, refused=True)
    limited = _turn_usage_limit(inputs, cycle, AGGREGATOR_ROLE, failure)
    outcome = limited or _checked_summary(spec, inputs, cycle, loaded, failure)
    return _keeping_stream(outcome, inputs, AGGREGATOR_ROLE, runner)


def _run_manifest_turns(
    spec: EngineRoundSpec,
    inputs: EnginePassInputs,
    cycle: int,
    loaded: _Loaded,
    manifest: LoadedEngineManifest,
    prepared: _ReviewPassInputs,
) -> tuple[ValidatedSummary, ShardedRun] | _Failure:
    """The manifest path: every role, the completion check, then aggregation."""
    ran = _run_roles(inputs, cycle, prepared)
    if isinstance(ran, _Failure):
        return ran
    completion_blocked = _run_completion(inputs, cycle, loaded, manifest)
    if completion_blocked is not None:
        return completion_blocked
    validated = _run_aggregation(spec, inputs, cycle, loaded, manifest, ran)
    if isinstance(validated, _Failure):
        return validated
    return validated, ran


def _check_session(
    spec: EngineRoundSpec,
    inputs: EnginePassInputs,
    cycle: int,
    loaded: _Loaded,
    failure: SummaryFailure | None,
    report: EngineTurnReport | None,
) -> ValidatedSummary | _Failure:
    """A process error outranks the report. Only the previewed summary may advance."""
    limited = _turn_usage_limit(inputs, cycle, ENGINE_TURN_ROLE, failure)
    if limited is not None:
        return limited
    if (
        failure is None
        and report
        and report.ticket_read_error
        and report.ticket_read_error.strip()
    ):
        return _park(
            inputs,
            cycle,
            PLAN_MISSING_CONTEXT_BLOCKER_REASON,
            _clean(report.ticket_read_error),
        )
    checked = _checked_summary(
        spec,
        inputs,
        cycle,
        loaded,
        failure,
        also_retryable=frozenset({EngineRoundFailure.ENGINE_NO_SUMMARY}),
    )
    if isinstance(checked, _Failure):
        return checked
    if (
        report is None
        or report.reviewed_sha != loaded.head
        or report.summary_sha256 != summary_sha256(checked.summary)
    ):
        invalid = _turn_failure(CODEX_REVIEW_UNPARSEABLE)
        return _agent_block(
            inputs,
            cycle,
            invalid.reason,
            invalid.detail,
            failure_reason=invalid.failure_reason,
        )
    return checked


def _read_report(
    inputs: EnginePassInputs,
    session: SessionRound,
    content: str | None,
) -> tuple[EngineTurnReport | None, ExecutorFailureCategory | None]:
    """Claim reported posts before any further I/O, even for rejected evidence."""
    report, category = _parse_codex_output(
        content, validator=EngineTurnReport.model_validate
    )
    delivery: PostReportFields | None = report
    if delivery is None:
        delivery, _ = _parse_codex_output(
            content, validator=PostReportFields.model_validate
        )
    if delivery and (delivery.posted_comment_ids or delivery.post_failure_reason):
        session.posts.add(delivery.posted_comment_ids, delivery.post_failure_reason)
        union_posted_comments(
            inputs.task,
            {"posted_comment_ids": session.posts.ids},
            session_id=inputs.session_id,
        )
    return report, category


def _run_one_turn(
    spec: EngineRoundSpec, inputs: EnginePassInputs, cycle: int, loaded: _Loaded
) -> tuple[ValidatedSummary, ShardedRun] | _Failure:
    """The manifest-less path (#4332): one codex turn, the skill writes the summary.

    A read-only guard refusal of the turn parks the round, non-retryable. A
    turn that exits cleanly without writing a summary is ``engine_no_summary``
    and retry-eligible here, as ``cw review engine record`` exit 3 is on
    claude-native; on the manifest path cw writes the summary, so the same
    failure there is an environment fault and stays non-retryable.
    """
    session = inputs.session_round
    if session is None:
        return _park(
            inputs,
            cycle,
            PLAN_MISSING_CONTEXT_BLOCKER_REASON,
            "engine skill requires a REVIEW session",
        )
    runner = StreamKeepingRunner(relabeled(inputs.runner, UsageStage.ENGINE_TURN))
    launched = datetime.now(UTC)
    refused: _Failure | None = None
    failure = None
    try:
        failure = run_codex_engine_turn(
            session_round=session,
            reviewed_sha=loaded.head,
            round_id=loaded.round_id,
            skill=spec.context.skill,
            runner=runner,
            worktree=inputs.worktree,
            skill_md=loaded.skill_md,
            args_line=loaded.args_line,
            delta_instructions=_delta_instructions(loaded),
            model=inputs.model,
            reasoning_effort=inputs.reasoning_effort,
            timeout_seconds=inputs.wall_clock_budget_seconds,
            owner=inputs.owner,
        )
    except ReadOnlyTurnRefusedError as exc:
        refused = _park(inputs, cycle, exc.reason, exc.details)
    finally:
        content = runner.kept.result.output_file_content if runner.kept else None
        report, category = _read_report(inputs, session, content)
        ingest_pending(
            inputs.worktree,
            client=session.client,
            ticket_id=inputs.task.ticket_id,
            allow_fetch=True,
        )
    try:
        checked = refused or _check_session(
            spec, inputs, cycle, loaded, failure, report
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
        # Git can fail after the session posts. Keep the stream and let
        # dispatch store the reported IDs with the blocked result.
        category = "runtime_error"
        fault = _turn_failure(
            COMPLETION_REASON_CHECK_UNVERIFIABLE,
            _clean(f"Git or summary verification failed: {type(exc).__name__} {exc}"),
        )
        checked = _agent_block(inputs, cycle, fault.reason, fault.detail)
    # Only accepted evidence makes silence a delivery failure.
    if (
        isinstance(checked, ValidatedSummary)
        and report
        and not report.posted_comment_ids
        and not report.post_failure_reason
    ):
        session.posts.report([], None, label="REVIEW", expected=True)
    if runner.kept:
        _check_snapshot(session, launched)
        inputs.snapshots.resolve(inputs.task, "review")
    validated = _keeping_stream(
        checked,
        inputs,
        ENGINE_TURN_ROLE,
        runner,
        refused=refused is not None,
        category=category if failure is None else None,
    )
    if isinstance(validated, _Failure):
        return validated
    return validated, ShardedRun([], [], {}, [], [])


def _synthesize(
    inputs: EnginePassInputs,
    prepared: _ReviewPassInputs,
    validated: ValidatedSummary,
    run: ShardedRun,
) -> tuple[AutoDevResult, ReviewVerdict | None]:
    """The verdict from the one engine document; nothing can reject it (R20)."""
    result, verdict = synthesize_codex_review_result(
        task=inputs.task,
        worktree=inputs.worktree,
        documents=[validated.document],
        failures=[],
        diff=prepared.diff,
        reviewed_sha=prepared.reviewed_sha,
        session_id=inputs.session_id,
        default_branch=inputs.base_branch,
        fix_loop_enabled=inputs.fix_loop_enabled,
        metrics_by_role=run.metrics_by_role,
        agent_spec_status=prepared.agent_spec_status,
        review_config=prepared.review_config,
        # R20: this lane never rejects an engine finding, so the
        # finding-disposition ledger is not applied.
        finding_dispositions={},
        pre_validation_rejected=run.pre_validation_rejected,
        claim_tier_enabled=inputs.claim_tier_enabled,
        disposition_drift_check_enabled=inputs.disposition_drift_check_enabled,
        settled_suppression=inputs.settled_suppression,
    )
    if verdict is not None and run.coverage:
        verdict = verdict.model_copy(update={"shards": run.coverage})
    return result, verdict


def _prepare(inputs: EnginePassInputs, loaded: _Loaded) -> _ReviewPassInputs:
    return _prepare_review_pass(
        inputs.task,
        inputs.worktree,
        loaded.setup.diff_base if loaded.setup is not None else inputs.base_branch,
        config_branch=inputs.config_branch,
        delta_from_sha=loaded.setup.basis.prior_head
        if loaded.setup is not None
        else None,
        prior_open_findings=inputs.prior_open_findings,
        engine_roster=_engine_roster(loaded),
        snapshots=inputs.snapshots,
    )


def run_engine_pass(
    spec: EngineRoundSpec,
    inputs: EnginePassInputs,
    *,
    cycle: int,
    round_id: str | None = None,
) -> EnginePassOutcome:
    """Run one full or delta engine pass; see the module docstring for the steps.

    *round_id* defaults to a fresh ``codex-<cycle>-<hex>`` id. A prompt the
    planner cannot fit raises :class:`~cw.codex_review.ReviewInputTooLargeError`.
    """
    rid = round_id or f"codex-{cycle}-{uuid.uuid4().hex[:12]}"
    diff_base = _diff_base(spec, inputs, cycle)
    if isinstance(diff_base, _Failure):
        return EnginePassOutcome(diff_base.result, None, None)
    loaded = _materialize_roster(spec, inputs, cycle, rid, diff_base)
    if isinstance(loaded, _Failure):
        return EnginePassOutcome(loaded.result, None, None)
    _log.info(
        "codex engine round: ticket=%s cycle=%d roles=%d round_id=%s",
        inputs.task.ticket_id,
        cycle,
        0 if loaded.manifest is None else len(loaded.manifest.agent_specs),
        rid,
    )
    previous = spec.mode
    current: Literal["skill", "roles"] = "skill" if loaded.manifest is None else "roles"
    if previous != current:
        _log.info(
            "codex engine mode changed ticket=%s cycle=%d previous=%s current=%s",
            inputs.task.ticket_id,
            cycle,
            previous,
            current,
        )
    spec.mode = current
    prepared = _prepare(inputs, loaded)
    turns = (
        _run_one_turn(spec, inputs, cycle, loaded)
        if loaded.manifest is None
        else _run_manifest_turns(spec, inputs, cycle, loaded, loaded.manifest, prepared)
    )
    if isinstance(turns, _Failure):
        return EnginePassOutcome(turns.result, None, prepared)
    validated, ran = turns
    result, verdict = _synthesize(inputs, prepared, validated, ran)
    return EnginePassOutcome(result, verdict, prepared)
