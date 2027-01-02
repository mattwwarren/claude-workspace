"""One codex review session per round (#4603, RFC 0028 P3).

One ``codex exec`` turn reads the ticket, spawns a reviewer subagent per roster
role, posts their findings and returns every reviewer document in one envelope.
cw checks the envelope, parses each document the way the per-role path does and
returns the same :class:`~cw.codex_review._shard_run.ShardedRun`, so synthesis,
the ledger and the fix loop do not know which path ran.

A diff over the prompt limit runs one turn per shard under one deadline. A turn
that fails as a whole fails every role of its shard; a reviewer that is missing
or failed fails alone. cw writes the turn's output to
:data:`~cw.codex_review._session_prompt.FINDINGS_PATH` for people to read.
"""

from __future__ import annotations

import json
import logging
import shutil
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from cw._text import redact
from cw.atomic import atomic_write_text
from cw.auto_dev_result.schema._vocab import PLAN_MISSING_CONTEXT_BLOCKER_REASON
from cw.bindings_block import bindings_block_for, tickets_on_github
from cw.codex_review._audit_events import _parse_codex_audit_events
from cw.codex_review._const import (
    _CATEGORY_TO_REASON,
    CODEX_BUDGET_EXHAUSTED,
    CODEX_ERROR,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_REVIEWER_LABEL,
)
from cw.codex_review._role_persist import (
    KeptTurn,
    StreamKeepingRunner,
    _persist_codex_role_document,
    persist_turn_stream,
)
from cw.codex_review._roles import (
    _PAREN_TO_BRACKET,
    _codex_scratch_dir,
    _parse_codex_output,
    _process_failure,
    _role_budget,
    _role_deadline,
    _run_codex_with_audit_degrade,
)
from cw.codex_review._session_prompt import (
    FINDINGS_PATH,
    render_session_prompt,
    write_role_prompts,
)
from cw.codex_review._shard import plan_prompt_shards
from cw.codex_review._shard_run import ShardedRun, _ShardResult, merge_shard_results
from cw.codex_runner import build_codex_exec_argv, relabeled
from cw.models.bindings import Harness
from cw.models.enums import Stage
from cw.openai_strict_schema import to_openai_strict_schema
from cw.plan_review._post_report import PostReportFields
from cw.read_only_guard import SESSION_REVIEW_ROLE, ReadOnlyTurnRefusedError
from cw.review_findings import (
    RejectedFinding,
    ReviewerFindingsDocument,
    ReviewerRunFailure,
    _best_effort_discarded_tally,
    parse_reviewer_document,
)
from cw.stage_skill import ReviewSkill, StageSkillError, load_review_skill
from cw.ticket_snapshot import ingest_pending, is_github, refreshed_since

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    # Type-only: cw.codex_plan imports this package.
    from cw.codex_plan._turn_io import TurnLog
    from cw.codex_review._context import _ReviewPassInputs
    from cw.codex_runner import CodexRunner
    from cw.executor_diagnostics import ExecutorFailureCategory, ExecutorName
    from cw.models import ClientConfig, TicketTask
    from cw.read_only_guard import TurnOwner

_log = logging.getLogger(__name__)

#: The friction token of a round off GitHub that submitted no ticket snapshot.
SNAPSHOT_NOT_REFRESHED: Final = (
    "codex review ticket snapshot not refreshed: ticket constraints came from "
    "the stored snapshot, if any"
)
#: What a confirm round that could not read the ticket tells the operator (#4702).
CONFIRM_TICKET_ACCESS_HINT: Final = (
    "A confirm session's harness must allow subagents, network access, reading and "
    "commenting on the ticket, and a writable temporary directory; cw passes no "
    "sandbox or permission flag. To run one call per reviewer instead, set "
    "codex_review_per_role: true on the lane. On a tracker other than GitHub "
    "Issues, if the client sets bindings.tickets, its mcp map also needs an entry "
    "for the confirm harness (codex or claude-native), or the lane needs "
    "codex_review_per_role: true. A client with no bindings.tickets block needs "
    "no entry."
)
_MAX_DETAIL_CHARS: Final = 500
_NO_DOCUMENT: Final = "no document for this role"
_UNNAMED_REVIEWER: Final = "unnamed reviewer"


class SessionRoundDocument(PostReportFields):
    """What one review turn answers."""

    reviewed_sha: str
    documents: list[ReviewerFindingsDocument]
    ticket_read_error: str | None = None


@dataclass(frozen=True)
class SessionRound:
    """What a one-turn round needs besides the prepared pass.

    *posts* collects what every turn of the run reported posting; the caller
    stamps it on the final result. *ticket_errors* and *process_failures* say why
    a pass ended as it did: one line per answer that could not read the ticket,
    and the reason of each turn that failed as a process.
    """

    client: ClientConfig
    task: TicketTask
    posts: TurnLog
    ticket_errors: list[str] = field(default_factory=list)
    process_failures: list[str] = field(default_factory=list)

    def for_one_pass(self) -> SessionRound:
        """This round with its own empty failure lists; *posts* stays shared."""
        return replace(self, ticket_errors=[], process_failures=[])


class ProcessFailure(NamedTuple):
    """How a turn failed as a process, in the per-role path's vocabulary."""

    category: ExecutorFailureCategory
    reason: str
    detail: str


class _Envelope(NamedTuple):
    """A parsed answer, its documents still raw: each one is parsed alone."""

    report: SessionRoundDocument
    documents: list[object]


@dataclass
class _Outcome:
    """One turn's result while it is assembled."""

    docs: dict[str, ReviewerFindingsDocument] = field(default_factory=dict)
    failures: list[ReviewerRunFailure] = field(default_factory=list)
    rejected: list[RejectedFinding] = field(default_factory=list)
    #: The stream bundle's category; ``None`` when nothing failed.
    category: ExecutorFailureCategory | None = None
    #: A guard refusal or an unreadable ticket: no later shard is worth a turn.
    stop: bool = False


@dataclass(frozen=True)
class _Turns:
    """What every turn of one round shares."""

    prepared: _ReviewPassInputs
    spec: SessionRound
    runner: CodexRunner
    worktree: Path
    model: str | None
    reasoning_effort: str | None
    session_id: str
    owner: TurnOwner
    total: int


def session_round_schema() -> dict[str, Any]:
    """The strict output schema of one review turn."""
    return to_openai_strict_schema(SessionRoundDocument.model_json_schema())


def _clean(text: str) -> str:
    """Model-supplied *text* for a failure: one line, redacted and bounded."""
    line = redact(" ".join(text.split())).translate(_PAREN_TO_BRACKET)
    return line[:_MAX_DETAIL_CHARS]


def _validate_envelope(data: object) -> _Envelope:
    """Parse the envelope only; one bad document must not lose the others."""
    documents = data.get("documents") if isinstance(data, dict) else None
    if isinstance(data, dict) and isinstance(documents, list):
        report = SessionRoundDocument.model_validate({**data, "documents": []})
        return _Envelope(report, documents)
    msg = "the review turn's answer is not an object with a documents list"
    raise ValueError(msg)


def _raw_documents(content: str | None) -> list[object]:
    """The documents of an answer that is not used, for the discarded tally."""
    try:
        data = json.loads(content or "")
    except (json.JSONDecodeError, RecursionError):
        return []
    documents = data.get("documents") if isinstance(data, dict) else None
    return documents if isinstance(documents, list) else []


def confirm_ticket_detail(detail: str) -> str:
    """*detail* of a confirm that could not read the ticket, with what to allow."""
    return f"{detail} {CONFIRM_TICKET_ACCESS_HINT}"


def _role_name(raw: object) -> str:
    """The reviewer a raw document names, as it is safe to show."""
    name = raw.get("reviewer_role") if isinstance(raw, dict) else None
    cleaned = _clean(name) if isinstance(name, str) else ""
    return cleaned or _UNNAMED_REVIEWER


def _fail_all(
    roles: Sequence[str],
    reason: str,
    detail: str,
    *,
    raw: Sequence[object] = (),
    restored: bool = False,
) -> list[ReviewerRunFailure]:
    """One failure per role, each with the tally of the document it lost."""
    tallies: dict[str, tuple[int, dict[str, int]]] = {}
    for document in raw:
        tallies.setdefault(_role_name(document), _best_effort_discarded_tally(document))
    failures: list[ReviewerRunFailure] = []
    for role in roles:
        count, severities = tallies.get(role, (0, {}))
        failures.append(
            ReviewerRunFailure(
                role=role,
                reason=reason,
                detail=detail,
                discarded_finding_count=count,
                discarded_finding_severities=severities,
                restored=restored,
            )
        )
    return failures


def _unparseable(raw: object, role: str, detail: str) -> ReviewerRunFailure:
    """A document that cannot be used, with the tally of what it claimed."""
    count, severities = _best_effort_discarded_tally(raw)
    return ReviewerRunFailure(
        role=role,
        reason=CODEX_REVIEW_UNPARSEABLE,
        detail=detail,
        discarded_finding_count=count,
        discarded_finding_severities=severities,
    )


def _add_document(
    raw: object,
    role: str,
    outcome: _Outcome,
    session_id: str,
    backend: ExecutorName,
) -> None:
    """Parse one roster role's document into *outcome*.

    The document model refuses ``failed`` with findings. Such a reviewer's
    findings are kept: the document is rewritten to ``degraded`` and the role
    still fails.
    """
    payload = dict(raw) if isinstance(raw, dict) else {}
    failed = payload.get("status") == "failed"
    reported = str(payload.get("detail") or "").strip() or "no reason given"
    if failed and payload.get("findings"):
        payload |= {"status": "degraded", "detail": reported}
    try:
        document, rejected = parse_reviewer_document(payload)
    except (ValueError, RecursionError):
        outcome.failures.append(_unparseable(raw, role, "document not usable"))
        return
    outcome.rejected.extend(rejected)
    _persist_codex_role_document(
        session_id=session_id, role=role, doc=document, backend=backend
    )
    if failed:
        outcome.failures.append(
            ReviewerRunFailure(
                role=role,
                reason=CODEX_ERROR,
                detail=_clean(f"reviewer reported failed: {reported}"),
            )
        )
    if not failed or document.findings:
        outcome.docs[role] = document


def _role_pass(
    raw_documents: Sequence[object],
    roles: Sequence[str],
    session_id: str,
    backend: ExecutorName,
) -> _Outcome:
    """Every raw document parsed alone; a role without one is a failure."""
    outcome = _Outcome()
    seen: set[str] = set()
    for raw in raw_documents:
        name = raw.get("reviewer_role") if isinstance(raw, dict) else None
        if not isinstance(name, str) or name not in roles:
            detail = "document names no reviewer of this round"
            outcome.failures.append(_unparseable(raw, _role_name(raw), detail))
        elif name in seen:
            detail = "second document for this role"
            outcome.failures.append(_unparseable(raw, name, detail))
        else:
            seen.add(name)
            _add_document(raw, name, outcome, session_id, backend)
    outcome.failures.extend(
        ReviewerRunFailure(
            role=role, reason=CODEX_REVIEW_UNPARSEABLE, detail=_NO_DOCUMENT
        )
        for role in roles
        if role not in seen
    )
    if outcome.failures:
        outcome.category = "semantic_validation_failure"
    return outcome


def _ticket_error(outcome: _Outcome, detail: str, roles: Sequence[str]) -> _Outcome:
    """*outcome* of a session that could not read the ticket.

    Its documents and rejects stay. Every roster role fails with *detail*, the
    ticket error, in place of its own failure, whose tally it keeps.
    """
    failures: list[ReviewerRunFailure] = []
    for role in roles:
        severities: dict[str, int] = {}
        for own in (f for f in outcome.failures if f.role == role):
            for severity, count in own.discarded_finding_severities.items():
                severities[severity] = severities.get(severity, 0) + count
        failures.append(
            ReviewerRunFailure(
                role=role,
                reason=PLAN_MISSING_CONTEXT_BLOCKER_REASON,
                detail=detail,
                discarded_finding_count=sum(severities.values()),
                discarded_finding_severities=severities,
            )
        )
    failures.extend(f for f in outcome.failures if f.role not in roles)
    return _Outcome(
        outcome.docs, failures, outcome.rejected, category="runtime_error", stop=True
    )


def judge_answer(
    content: str | None,
    *,
    failed: ProcessFailure | None,
    roles: Sequence[str],
    reviewed_sha: str,
    session_id: str,
    backend: ExecutorName,
    session_round: SessionRound,
    worktree: Path,
) -> _Outcome:
    """What a turn the read-only guard accepted produced; first match wins.

    *content* is the turn's answer whatever harness ran it, and *failed* is set
    only when its process timed out, did not start or exited non-zero.
    """
    posts = session_round.posts
    if failed is None and content is not None:
        atomic_write_text(worktree / FINDINGS_PATH, content)
    envelope, category = _parse_codex_output(content, validator=_validate_envelope)
    error = "" if envelope is None else (envelope.report.ticket_read_error or "")
    if envelope is not None:
        ids = envelope.report.posted_comment_ids
        reason = envelope.report.post_failure_reason
        if failed is None and not error.strip():
            posts.report(ids, reason, label="REVIEW", expected=True)
        else:
            posts.add(ids, reason)
    if failed is not None:
        session_round.process_failures.append(failed.reason)
        failures = _fail_all(
            roles, failed.reason, failed.detail, raw=_raw_documents(content)
        )
        return _Outcome(failures=failures, category=failed.category)
    if envelope is None:
        category = category or "schema_mismatch"
        failures = _fail_all(
            roles, _CATEGORY_TO_REASON[category], "", raw=_raw_documents(content)
        )
        return _Outcome(failures=failures, category=category)
    if envelope.report.reviewed_sha != reviewed_sha:
        reported = _clean(envelope.report.reviewed_sha)
        detail = f"the turn reviewed {reported}, not {reviewed_sha}"
        failures = _fail_all(
            roles, CODEX_REVIEW_UNPARSEABLE, detail, raw=envelope.documents
        )
        return _Outcome(failures=failures, category="semantic_validation_failure")
    outcome = _role_pass(envelope.documents, roles, session_id, backend)
    if not error.strip():
        return outcome
    detail = _clean(f"the review session could not read the ticket: {error}")
    session_round.ticket_errors.append(detail)
    return _ticket_error(outcome, detail, roles)


def _judge(turns: _Turns, kept: KeptTurn) -> _Outcome:
    """:func:`judge_answer` of one codex turn."""
    result = kept.result
    clean_exit = not result.timed_out and result.returncode == 0
    return judge_answer(
        result.output_file_content,
        failed=None if clean_exit else ProcessFailure(*_process_failure(result)),
        roles=turns.prepared.roles,
        reviewed_sha=turns.prepared.reviewed_sha,
        session_id=turns.session_id,
        backend="codex",
        session_round=turns.spec,
        worktree=turns.worktree,
    )


def _refused(
    turns: _Turns, exc: ReadOnlyTurnRefusedError, kept: KeptTurn | None
) -> _Outcome:
    """A turn the read-only guard refused, before launch or after a write."""
    content = None if kept is None else kept.result.output_file_content
    envelope, _category = _parse_codex_output(content, validator=_validate_envelope)
    if envelope is not None:
        report = envelope.report
        turns.spec.posts.add(report.posted_comment_ids, report.post_failure_reason)
    failures = _fail_all(
        turns.prepared.roles,
        exc.reason,
        exc.details,
        raw=_raw_documents(content),
        restored=exc.restored,
    )
    return _Outcome(failures=failures, category="runtime_error", stop=True)


def _log_turn(
    turns: _Turns, outcome: _Outcome, kept: KeptTurn | None, shard: int
) -> None:
    metrics = _parse_codex_audit_events(
        "" if kept is None else kept.result.stdout,
        duration_seconds=0.0 if kept is None else kept.duration_seconds,
    )
    failed = list(dict.fromkeys(failure.role for failure in outcome.failures))
    _log.info(
        "codex review session turn ticket=%s shard=%d/%d ok=%s failed=%s thread=%s"
        " input_tokens=%s output_tokens=%s",
        turns.spec.task.ticket_id,
        shard,
        turns.total,
        [role for role in turns.prepared.roles if role not in failed],
        failed,
        metrics.get("thread_id"),
        metrics.get("input_tokens"),
        metrics.get("output_tokens"),
    )


def _run_turn(
    turns: _Turns,
    skill: ReviewSkill,
    prompts_by_role: Mapping[str, str],
    *,
    shard: int,
    timeout_seconds: int | None,
) -> tuple[_Outcome, bool]:
    """One guarded codex turn over one set of role prompts.

    Returns the outcome and whether codex was launched. The ticket a session left
    under ``.cw/`` is recorded whatever the outcome.
    """
    client, ticket_id = turns.spec.client, turns.spec.task.ticket_id
    role_files = write_role_prompts(turns.worktree, prompts_by_role)
    prompt = render_session_prompt(
        skill=skill,
        ticket_id=ticket_id,
        client_name=client.name,
        reviewed_sha=turns.prepared.reviewed_sha,
        role_files=role_files,
        github=tickets_on_github(client),
        bindings_block=bindings_block_for(
            client, Harness.CODEX, ticket_id, stage=Stage.REVIEW
        ),
        shard=shard,
        shard_count=turns.total,
        reviewer_label=CODEX_REVIEWER_LABEL,
    )
    runner = StreamKeepingRunner(relabeled(turns.runner, role=SESSION_REVIEW_ROLE))
    # One scratch dir per turn, as run_codex_roles has one per call: no output
    # file of an earlier shard can be read as this turn's.
    scratch = _codex_scratch_dir(uuid.uuid4().hex)
    schema_path, output_path = scratch / "schema.json", scratch / "output.json"
    try:
        schema_path.write_text(json.dumps(session_round_schema()), encoding="utf-8")
        argv = build_codex_exec_argv(
            model=turns.model,
            reasoning_effort=turns.reasoning_effort,
            schema_path=schema_path,
            output_path=output_path,
        )
        try:
            result, argv = _run_codex_with_audit_degrade(
                runner,
                turns.worktree,
                argv,
                timeout_seconds,
                prompt,
                guard=turns.owner.guard(turns.worktree, SESSION_REVIEW_ROLE),
            )
        except ReadOnlyTurnRefusedError as exc:
            kept = runner.kept
            outcome = _refused(turns, exc, kept)
        else:
            kept = runner.kept or KeptTurn(result, argv, 0.0)
            outcome = _judge(turns, kept)
        if kept is not None and outcome.category is not None:
            persist_turn_stream(
                session_id=turns.session_id,
                role=SESSION_REVIEW_ROLE,
                category=outcome.category,
                turn=kept,
                schema_path=schema_path,
                output_path=output_path,
            )
    finally:
        ingest_pending(
            turns.worktree, client=client, ticket_id=ticket_id, allow_fetch=True
        )
        shutil.rmtree(scratch, ignore_errors=True)
    _log_turn(turns, outcome, kept, shard)
    return outcome, kept is not None


def _check_snapshot(spec: SessionRound, launched: datetime) -> None:
    """Name a round off GitHub that left no fresh ticket snapshot. Never blocks."""
    if is_github(spec.client) or refreshed_since(spec.task, launched, stage="review"):
        return
    _log.warning(
        "codex review ticket snapshot not refreshed ticket=%s client=%s",
        spec.task.ticket_id,
        spec.client.name,
    )
    if SNAPSHOT_NOT_REFRESHED not in spec.posts.friction:
        spec.posts.note(SNAPSHOT_NOT_REFRESHED)


def run_session_round(
    prepared: _ReviewPassInputs,
    *,
    session_round: SessionRound,
    runner: CodexRunner,
    worktree: Path,
    model: str | None,
    reasoning_effort: str | None,
    wall_clock_budget_seconds: int | None,
    session_id: str,
    max_prompt_chars: int | None,
    owner: TurnOwner,
) -> ShardedRun:
    """Run every role of *prepared* in one codex turn, or one turn per shard.

    ``run_prepared_roles``' contract: the same planner, the same shared deadline
    and the same result. ``metrics_by_role`` is empty, because one turn's usage is
    not one reviewer's.
    """
    plans = (
        plan_prompt_shards(prepared, max_prompt_chars)
        if max_prompt_chars is not None
        else []
    )
    prompt_sets = [plan.prompts_by_role for plan in plans] or [prepared.prompts_by_role]
    turns = _Turns(
        prepared=prepared,
        spec=session_round,
        runner=runner,
        worktree=worktree,
        model=model,
        reasoning_effort=reasoning_effort,
        session_id=session_id,
        owner=owner,
        total=len(prompt_sets),
    )
    deadline = _role_deadline(wall_clock_budget_seconds)
    round_start, launched = datetime.now(UTC), False
    results: list[_ShardResult] = []
    skill = None
    for shard, prompts_by_role in enumerate(prompt_sets, start=1):
        (worktree / FINDINGS_PATH).unlink(missing_ok=True)
        budget = _role_budget(deadline)
        if budget.exhausted:
            _log.warning(
                "codex review session turn skipped: budget exhausted ticket=%s"
                " shard=%d/%d",
                session_round.task.ticket_id,
                shard,
                turns.total,
            )
            outcome = _Outcome(
                failures=_fail_all(prepared.roles, CODEX_BUDGET_EXHAUSTED, "")
            )
        else:
            try:
                if skill is None:
                    skill = load_review_skill(worktree)
            except StageSkillError as exc:
                outcome = _Outcome(
                    failures=_fail_all(
                        prepared.roles, CODEX_REVIEW_UNPARSEABLE, str(exc)
                    ),
                    stop=True,
                )
            else:
                outcome, ran = _run_turn(
                    turns,
                    skill,
                    prompts_by_role,
                    shard=shard,
                    timeout_seconds=budget.timeout_seconds,
                )
                launched = launched or ran
        results.append(
            _ShardResult(outcome.docs, outcome.failures, {}, outcome.rejected)
        )
        if outcome.stop:
            break
    if launched:
        _check_snapshot(session_round, round_start)
    if plans:
        # A stopped round still records the shards it never ran, as unreviewed.
        results += [_ShardResult({}, [], {}, []) for _ in plans[len(results) :]]
        return merge_shard_results(prepared.roles, plans, results)
    (only,) = results
    documents = [only.docs_by_role[r] for r in prepared.roles if r in only.docs_by_role]
    return ShardedRun(documents, only.failures, {}, only.rejected, coverage=[])
