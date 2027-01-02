"""One ``claude -p`` review session per confirm round (#4702, RFC 0028 P3b).

The Claude sibling of :func:`cw.codex_review._session_round.run_session_round`:
one call reads the ticket, spawns a reviewer subagent per roster role, posts
their findings and returns every reviewer document in one envelope. The answer
is judged by the same :func:`~cw.codex_review._session_round.judge_answer`, so
both harnesses fail the same way. The Claude path has no sharding.

The whole call runs inside one read-only guard (G4, #4249): a write refuses the
round, and what the session had already posted is still reported.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from cw.bindings_block import bindings_block_for, tickets_on_github
from cw.claude_review._roles import (
    ClaudeRolesOutcome,
    _Envelope,
    _guarded_turn,
    _persist_claude_role_diagnostics,
    _process_category,
    _read_envelope,
    _Refused,
    _refused_role,
)
from cw.claude_review._runner import build_claude_review_argv
from cw.codex_review._audit_events import _no_token_usage
from cw.codex_review._const import (
    _CATEGORY_TO_REASON,
    CODEX_BUDGET_EXHAUSTED,
    CODEX_REVIEW_UNPARSEABLE,
)
from cw.codex_review._roles import (
    _parse_codex_output,
    _role_budget,
    _role_deadline,
)
from cw.codex_review._session_prompt import (
    FINDINGS_PATH,
    render_session_prompt,
    write_role_prompts,
)
from cw.codex_review._session_round import (
    ProcessFailure,
    SessionRoundDocument,
    _check_snapshot,
    _fail_all,
    _raw_documents,
    _validate_envelope,
    judge_answer,
)
from cw.models.bindings import Harness
from cw.models.enums import Stage
from cw.read_only_guard import CLAUDE_SESSION_REVIEW_ROLE, ReadOnlyTurnRefusedError
from cw.stage_skill import ReviewSkill, StageSkillError, load_review_skill
from cw.ticket_snapshot import ingest_pending

if TYPE_CHECKING:
    from pathlib import Path

    from cw.claude_review._runner import ClaudeRunner, ClaudeRunResult
    from cw.codex_review._context import _ReviewPassInputs
    from cw.codex_review._session_round import SessionRound, _Outcome
    from cw.read_only_guard import TurnOwner

_log = logging.getLogger(__name__)


class _Turn(NamedTuple):
    """What the judging and logging steps need about the one call."""

    prepared: _ReviewPassInputs
    spec: SessionRound
    worktree: Path
    session_id: str
    argv: list[str]


def _nothing_ran(turn: _Turn, reason: str, detail: str) -> ClaudeRolesOutcome:
    """The round whose call was never launched."""
    failures = _fail_all(turn.prepared.roles, reason, detail)
    return ClaudeRolesOutcome([], failures, {}, [], None)


def _prompt(turn: _Turn, reviewer_label: str, skill: ReviewSkill) -> str:
    """Write the role files and render the session's prompt over them."""
    client, ticket_id = turn.spec.client, turn.spec.task.ticket_id
    return render_session_prompt(
        skill=skill,
        posted=turn.spec.posts.ids if client.review.engine is not None else (),
        ticket_id=ticket_id,
        client_name=client.name,
        reviewed_sha=turn.prepared.reviewed_sha,
        role_files=write_role_prompts(turn.worktree, turn.prepared.prompts_by_role),
        github=tickets_on_github(client),
        bindings_block=bindings_block_for(
            client, Harness.CLAUDE_NATIVE, ticket_id, stage=Stage.REVIEW
        ),
        shard=1,
        shard_count=1,
        reviewer_label=reviewer_label,
    )


def _refused_round(turn: _Turn, refused: _Refused) -> ClaudeRolesOutcome:
    """A call the guard refused: every role fails, and its posts are kept."""
    failure, _metrics, mutation = _refused_role(
        CLAUDE_SESSION_REVIEW_ROLE, turn.session_id, refused
    )
    content = (
        None
        if refused.result is None
        else _read_envelope(refused.result.stdout, refused.duration).document_text
    )
    answer, _category = _parse_codex_output(content, validator=_validate_envelope)
    if answer is not None:
        report = answer.report
        turn.spec.posts.add(report.posted_comment_ids, report.post_failure_reason)
    failures = _fail_all(
        turn.prepared.roles, failure.reason, failure.detail, raw=_raw_documents(content)
    )
    return ClaudeRolesOutcome([], failures, {}, [], mutation)


def _process_failure(
    result: ClaudeRunResult, envelope: _Envelope
) -> ProcessFailure | None:
    """How the call failed as a process, an ``is_error`` envelope included."""
    category = _process_category(result)
    if category is None and envelope.category == "runtime_error":
        category = envelope.category
    if category is None:
        return None
    return ProcessFailure(category, _CATEGORY_TO_REASON[category], "")


def _log_call(turn: _Turn, outcome: _Outcome, envelope: _Envelope) -> None:
    """One line per call; the cost is logged and never stored (ADR-0021)."""
    ticket_id, metrics = turn.spec.task.ticket_id, envelope.metrics
    failed = list(dict.fromkeys(failure.role for failure in outcome.failures))
    _log.info(
        "claude review session turn ticket=%s ok=%s failed=%s total_cost_usd=%s"
        " input_tokens=%s output_tokens=%s",
        ticket_id,
        [role for role in turn.prepared.roles if role not in failed],
        failed,
        envelope.cost_usd,
        metrics.get("input_tokens"),
        metrics.get("output_tokens"),
    )
    if envelope.category is None and _no_token_usage(metrics):
        _log.warning(
            "claude review session usage absent: ticket=%s session=%s "
            "(claude -p envelope carries no token usage; output format drift?)",
            ticket_id,
            turn.session_id,
        )


def _judged_round(
    turn: _Turn, result: ClaudeRunResult, duration: float
) -> ClaudeRolesOutcome:
    """What an accepted call produced, in roster order."""
    # Read after a failed process too, so ids it reported are not lost.
    envelope = _read_envelope(result.stdout, duration)
    outcome = judge_answer(
        envelope.document_text,
        failed=_process_failure(result, envelope),
        roles=turn.prepared.roles,
        reviewed_sha=turn.prepared.reviewed_sha,
        session_id=turn.session_id,
        backend="claude",
        session_round=turn.spec,
        worktree=turn.worktree,
    )
    category = outcome.category
    if category == "missing_output":
        category = envelope.category or category
    if category is not None:
        _persist_claude_role_diagnostics(
            session_id=turn.session_id,
            role=CLAUDE_SESSION_REVIEW_ROLE,
            category=category,
            result=result,
            argv=turn.argv,
            duration_seconds=duration,
            document_text=envelope.document_text,
        )
    _log_call(turn, outcome, envelope)
    documents = [outcome.docs[r] for r in turn.prepared.roles if r in outcome.docs]
    return ClaudeRolesOutcome(documents, outcome.failures, {}, outcome.rejected, None)


def run_claude_session(
    prepared: _ReviewPassInputs,
    *,
    session_round: SessionRound,
    runner: ClaudeRunner,
    worktree: Path,
    model: str | None,
    wall_clock_budget_seconds: int | None,
    session_id: str,
    owner: TurnOwner,
    reviewer_label: str,
) -> ClaudeRolesOutcome:
    """Run every role of *prepared* in one ``claude -p`` call.

    ``run_claude_roles``' contract, for one call: the same budget rule and the
    same result, with an empty ``metrics_by_role`` because one session's usage is
    not one reviewer's. The schema is the plain ``SessionRoundDocument`` one (the
    OpenAI-strict transform is codex-only). The ticket the session left under
    ``.cw/`` is recorded whatever the outcome.
    """
    schema = json.dumps(SessionRoundDocument.model_json_schema())
    argv = build_claude_review_argv(model=model, schema=schema)
    turn = _Turn(prepared, session_round, worktree, session_id, argv)
    (worktree / FINDINGS_PATH).unlink(missing_ok=True)
    budget = _role_budget(_role_deadline(wall_clock_budget_seconds))
    if budget.exhausted:
        _log.warning(
            "claude review session turn skipped: budget exhausted ticket=%s",
            session_round.task.ticket_id,
        )
        return _nothing_ran(turn, CODEX_BUDGET_EXHAUSTED, "")
    try:
        skill = load_review_skill(worktree)
    except StageSkillError as exc:
        return _nothing_ran(turn, CODEX_REVIEW_UNPARSEABLE, str(exc))
    # Written before the guard looks, so cw's own files are not the reviewer's.
    prompt = _prompt(turn, reviewer_label, skill)
    guard = owner.guard(worktree, CLAUDE_SESSION_REVIEW_ROLE)
    try:
        guard.before()
    except ReadOnlyTurnRefusedError as exc:
        return _nothing_ran(turn, exc.reason, exc.details)
    launched = datetime.now(UTC)
    try:
        ran = _guarded_turn(
            runner=runner,
            guard=guard,
            worktree=worktree,
            argv=argv,
            timeout_seconds=budget.timeout_seconds,
            prompt=prompt,
        )
    finally:
        ingest_pending(
            worktree,
            client=session_round.client,
            ticket_id=session_round.task.ticket_id,
            allow_fetch=True,
        )
    _check_snapshot(session_round, launched)
    if isinstance(ran, _Refused):
        return _refused_round(turn, ran)
    return _judged_round(turn, *ran)
