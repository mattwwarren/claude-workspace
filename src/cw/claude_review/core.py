"""One Claude review pass over a worktree: the Claude confirm round (#2791).

:func:`run_claude_review` mirrors :func:`cw.codex_review.run_review` and reuses
everything around the per-role call: :func:`_prepare_review_pass` (diff
capture, role selection, prompts), the reviewer document parser, consolidation
and :func:`synthesize_codex_review_result`. Only the runner is Claude's own: one
call per role (:mod:`cw.claude_review._roles`), or one session for the whole
round (:mod:`cw.claude_review._session`, #4702).

Two things differ from a codex pass:

- The diff base is ``base_ref`` when given (the convergence ledger's pinned
  ``diff_base``, the merge-base with the default branch, #2800), while
  ``default_branch`` still feeds scope measurement.
- Every blocker's ``details`` starts ``backend=claude; `` and a rendered
  verdict is titled ``## Claude Review Verdict``, so a Claude failure is never
  read as a codex one.

``backend_down`` is computed from the per-role failures before synthesis (no
document, and every failure a backend-side ``CODEX_ERROR`` or
``CODEX_MODEL_CAPACITY``; for a session its process must also have failed, since
its subagents can fail on a healthy backend), so neither consumer re-parses
``details`` text.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from cw.auto_dev_result.schema._vocab import PLAN_MISSING_CONTEXT_BLOCKER_REASON
from cw.claude_review._roles import run_claude_roles
from cw.claude_review._session import run_claude_session
from cw.codex_review._const import BACKEND_DOWN_REASONS
from cw.codex_review._context import _prepare_review_pass
from cw.codex_review._shard import ReviewInputTooLargeError
from cw.codex_review._verdict import make_codex_blocked, synthesize_codex_review_result
from cw.read_only_guard import SNAPSHOT_FAILED, TurnOwner
from cw.ticket_snapshot import DEFAULT_SNAPSHOT_CONTEXT

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.claude_review._roles import ClaudeRolesOutcome
    from cw.claude_review._runner import ClaudeRunner
    from cw.codex_review._context import _ReviewPassInputs
    from cw.codex_review._session_round import SessionRound
    from cw.models import TicketTask
    from cw.review_convergence import ResolutionSpec
    from cw.review_findings import (
        ReviewerFindingsDocument,
        ReviewerRunFailure,
        ReviewVerdict,
    )
    from cw.ticket_snapshot import SnapshotContext

#: The Step 4b comment title and artifact-header label for a Claude round.
CLAUDE_REVIEWER_LABEL = "Claude"
#: Prefix of every ``Blocker.details`` a Claude round builds.
CLAUDE_BACKEND_DETAILS_PREFIX = "backend=claude; "
#: Prefix of the session id a confirm round files its diagnostics bundles under
#: (``cw review confirm`` and the codex-lane gate both build ``<prefix><sid>``).
CONFIRM_SESSION_ID_PREFIX = "confirm-"


class ClaudeReviewRound(NamedTuple):
    """One Claude pass: the result, its verdict, and whether the backend was down."""

    result: AutoDevResult
    verdict: ReviewVerdict | None
    backend_down: bool


def _backend_down(
    documents: list[ReviewerFindingsDocument], failures: list[ReviewerRunFailure]
) -> bool:
    """No document, and every failed role failed on the backend side.

    A timeout or a ``budget_exhausted`` skip is not an outage: the backend
    may be healthy and merely slow, and neither counts toward the
    consecutive-outage cap. Nor is a role the read-only guard did not launch
    because its before-snapshot failed (#4249): its ``codex_error`` names a
    local git read, not the backend.
    """
    return (
        not documents
        and bool(failures)
        and all(
            failure.reason in BACKEND_DOWN_REASONS and failure.detail != SNAPSHOT_FAILED
            for failure in failures
        )
    )


def _with_backend_prefix(result: AutoDevResult) -> AutoDevResult:
    blocker = result.blocker
    if blocker is None:
        return result
    prefixed = blocker.model_copy(
        update={"details": CLAUDE_BACKEND_DETAILS_PREFIX + blocker.details}
    )
    return result.model_copy(update={"blocker": prefixed})


def _fail_if_prompt_too_large(
    prompts_by_role: dict[str, str], max_prompt_chars: int | None
) -> None:
    """Raise ``ReviewInputTooLargeError`` when a role prompt is over the limit.

    The Claude path has no sharding, so an oversized prompt fails loud before
    any backend call (#2980) instead of being sent whole. ``None`` never fails.
    """
    longest = max((len(prompt) for prompt in prompts_by_role.values()), default=0)
    if max_prompt_chars is not None and longest > max_prompt_chars:
        raise ReviewInputTooLargeError(actual_chars=longest, max_chars=max_prompt_chars)


def _verdictless_block(
    task: TicketTask, worktree: Path, *, reason: str, details: str
) -> ClaudeReviewRound:
    """A round that ends before synthesis, on a healthy backend."""
    blocked = make_codex_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=reason,
        retry_eligible=False,
        details=CLAUDE_BACKEND_DETAILS_PREFIX + details,
    )
    return ClaudeReviewRound(blocked, None, backend_down=False)


def _run_reviewers(
    prepared: _ReviewPassInputs,
    session: SessionRound | None,
    *,
    runner: ClaudeRunner,
    worktree: Path,
    model: str | None,
    wall_clock_budget_seconds: int | None,
    session_id: str,
    owner: TurnOwner,
) -> ClaudeRolesOutcome:
    """Every reviewer's document: one *session*, or one call per role."""
    if session is not None:
        return run_claude_session(
            prepared,
            session_round=session,
            runner=runner,
            worktree=worktree,
            model=model,
            wall_clock_budget_seconds=wall_clock_budget_seconds,
            session_id=session_id,
            owner=owner,
            reviewer_label=CLAUDE_REVIEWER_LABEL,
        )
    return run_claude_roles(
        runner=runner,
        worktree=worktree,
        roles=prepared.roles,
        prompts_by_role=prepared.prompts_by_role,
        model=model,
        wall_clock_budget_seconds=wall_clock_budget_seconds,
        session_id=session_id,
        owner=owner,
    )


def run_claude_review(
    *,
    runner: ClaudeRunner,
    task: TicketTask,
    worktree: Path,
    default_branch: str,
    base_ref: str | None,
    model: str | None,
    wall_clock_budget_seconds: int | None,
    session_id: str,
    settled_suppression: Callable[[ReviewVerdict], ReviewVerdict] | None = None,
    resolution: ResolutionSpec | None = None,
    max_prompt_chars: int | None = None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
    tolerated: frozenset[str] = frozenset(),
    base_branch: str,
    recovery_refs: list[str] | None = None,
    session_round: SessionRound | None = None,
) -> ClaudeReviewRound:
    """Run one full Claude review pass (no fix loop) and synthesize the result.

    *default_branch* is the trust root: the review configuration is read from
    it (``config_branch``). *base_branch* is the merge target the diff and scope
    measurement use (the row's base, RFC 0020 S3b).

    *tolerated* (#3693) is forwarded to the per-role read-only guard; an empty
    set changes nothing. *recovery_refs*, when given, receives every ref the
    guard pins while restoring a role's write (#4249).

    *settled_suppression* is forwarded to
    :func:`synthesize_codex_review_result`: the codex-lane gate passes the
    convergence ledger's ``suppress_settled`` so the round's result and verdict
    agree with the ledger's settled findings. ``None`` changes nothing.

    A role the read-only guard refused (G4, #4249) short-circuits synthesis:
    the round is a block with that refusal's reason
    (``CODEX_REVIEW_WORKTREE_MUTATED`` for an observed change,
    ``read_only_role_wrote`` for an unverifiable after-state),
    ``retry_eligible=False``, no verdict, and ``backend_down=False``. An
    attributable write was pinned under ``refs/cw/read-only-role-writes/`` and
    reset; anything else is left as found.

    *resolution* (#2980) makes the pass a conflict-resolution round over that
    spec. The resolution diff plus the branch's hunks in the files it touches
    can still be large, and this path has no sharding. So *max_prompt_chars*,
    when given, is checked against the longest rendered role prompt before any
    backend call: over it raises
    :class:`~cw.codex_review.ReviewInputTooLargeError`, which the caller maps to
    a content failure with nothing recorded. ``None`` applies no limit.

    *snapshots* (#3712) is forwarded to :func:`_prepare_review_pass`.

    *session_round* (#4702) runs the pass as one session: what it posted is added
    to ``session_round.posts``, and one that could not read the ticket is a
    ``plan_missing_context`` block with no verdict, whatever its reviewers found.
    The failures an earlier pass left on it are not this pass's.
    """
    session = session_round.for_one_pass() if session_round is not None else None
    prepared = _prepare_review_pass(
        task,
        worktree,
        base_ref or base_branch,
        config_branch=default_branch,
        backend="claude",
        resolution=resolution,
        snapshots=snapshots,
        session_round=session is not None,
    )
    _fail_if_prompt_too_large(prepared.prompts_by_role, max_prompt_chars)
    outcome = _run_reviewers(
        prepared,
        session,
        runner=runner,
        worktree=worktree,
        model=model,
        wall_clock_budget_seconds=wall_clock_budget_seconds,
        session_id=session_id,
        owner=TurnOwner.for_task(
            task, tolerated=tolerated, recovery_refs=recovery_refs
        ),
    )
    if outcome.mutation is not None:
        return _verdictless_block(
            task,
            worktree,
            reason=outcome.mutation.reason,
            details=f"role={outcome.mutation.role}; {outcome.mutation.describe()}",
        )
    if session is not None and session.ticket_errors:
        return _verdictless_block(
            task,
            worktree,
            reason=PLAN_MISSING_CONTEXT_BLOCKER_REASON,
            details=session.ticket_errors[0],
        )
    backend_down = _backend_down(outcome.documents, outcome.failures) and (
        session is None or bool(session.process_failures)
    )
    result, verdict = synthesize_codex_review_result(
        task=task,
        worktree=worktree,
        documents=outcome.documents,
        failures=outcome.failures,
        diff=prepared.diff,
        reviewed_sha=prepared.reviewed_sha,
        session_id=session_id,
        default_branch=base_branch,
        fix_loop_enabled=False,
        metrics_by_role=outcome.metrics_by_role,
        agent_spec_status=prepared.agent_spec_status,
        review_config=prepared.review_config,
        finding_dispositions=prepared.finding_dispositions,
        pre_validation_rejected=outcome.pre_validation_rejected,
        reviewer_label=CLAUDE_REVIEWER_LABEL,
        settled_suppression=settled_suppression,
    )
    return ClaudeReviewRound(_with_backend_prefix(result), verdict, backend_down)
