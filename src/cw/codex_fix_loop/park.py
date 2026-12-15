"""Terminal exit paths for the codex fix loop: park and clean-exit builders.

Each builder finalizes the persisted snapshot its result was derived from
(#1763), reconstructs the terminal published ``Review`` via
:func:`_finalize_review`, and threads the snapshot pointer into
``friction_highlights``. ``fix_loop_escalated`` is set once the cycle count
reaches :data:`_ESCALATE_AT_CYCLE`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.auto_dev_result import REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON
from cw.codex_fix_loop.convergence import _survivors_only_verdict
from cw.codex_fix_loop.coverage import NO_DELTA_GAP
from cw.codex_fix_loop.snapshot import _finalize_snapshot, _with_snapshot_pointer
from cw.codex_review import (
    _CATEGORY_TO_REASON,
    _TRANSIENT_FAILURE_REASONS,
    CODEX_FIX_DIRTY_START,
    CODEX_REVIEW_PARTIAL,
    make_codex_blocked,
    render_verdict_comment,
)
from cw.executor_diagnostics import (
    append_diagnostics_pointer,
    build_executor_failure,
    persist_diagnostics_bundle,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult, Health, Review
    from cw.codex_fix_loop.convergence import _OpenFindingKey
    from cw.codex_fix_loop.coverage import DeltaGap
    from cw.codex_fix_loop.snapshot import _PersistedSnapshot
    from cw.executor_diagnostics import ExecutorFailureCategory
    from cw.models import TicketTask
    from cw.review_convergence import UnreadFindings
    from cw.review_findings import AcceptedFinding, ReviewVerdict
    from cw.stage_verification.fence import FenceBreach

_log = logging.getLogger(__name__)

# Cycle at/after which Health.fix_loop_escalated is set — a loop that needed
# this many passes is operator-attention-worthy even when it eventually clears.
_ESCALATE_AT_CYCLE = 3

# #2984: the decided-constraint contest park reuses the documented reason the
# codex synthesis also parks a contested cycle 0 with. #3793: a converged loop
# still holding an evidence gap parks with it too (see `_held_exit`).
_REVIEW_OPERATOR_ACTIONABLE = REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON


def _finalize_review(
    *,
    cycle0_review: Review,
    final_verdict: ReviewVerdict,
    open_findings: dict[_OpenFindingKey, AcceptedFinding],
    cycle_count: int,
    had_real_commit: bool,
) -> Review:
    """Reconstruct the terminal published ``Review`` from authoritative sources.

    ``should_fix`` and ``agents_run`` are taken from the final cycle's own
    correctly-derived ``Review``. ``must_fix_initial`` comes from cycle 0's
    snapshot (captured before any defer stamping, so trivially correct).
    ``deferred`` is the cross-cycle survivor count. ``fix_cycles_used`` is the
    loop's own cycle counter — set explicitly here rather than inherited from
    ``final_verdict.review`` because ``synthesize_codex_review_result`` does not
    thread the cycle index through its internal ``consolidate_verdict`` call.
    ``had_real_commit`` is the loop's OR-across-cycles real-commit tracker
    (#1723) — true iff at least one fix cycle actually committed a change. It
    stays a plain bool while the loop runs and is mapped here, at the one
    boundary into ``Review``, to the named ``RealCommitOutcome`` (#1745):
    ``"committed"`` or ``"no_op"``. ``model_copy`` skips validators, so the
    named string is written directly.
    """
    return final_verdict.review.model_copy(
        update={
            "must_fix_initial": cycle0_review.must_fix_initial,
            "deferred": len(open_findings),
            "fix_cycles_used": cycle_count,
            "had_real_commit": "committed" if had_real_commit else "no_op",
            # #3055: the fix loop's operator-constraint source, stamped on
            # cycle 0's review before any exit.
            "operator_constraints_source": cycle0_review.operator_constraints_source,
        }
    )


def _apply_escalation(health: Health, cycle: int) -> Health:
    """Return *health* with ``fix_loop_escalated`` set when at/past the threshold."""
    if cycle >= _ESCALATE_AT_CYCLE:
        return health.model_copy(update={"fix_loop_escalated": True})
    return health


def _park_fix_failure(
    *,
    task: TicketTask,
    worktree: Path,
    session_id: str,
    cycle: int,
    category: ExecutorFailureCategory,
    stdout: str,
    stderr: str,
    exit_code: int | None,
    verdict: ReviewVerdict | None,
    snapshot: _PersistedSnapshot,
    reasoning_effort: str | None,
    left_edits: bool = False,
    restore_note: str | None = None,
    refined_reason: str | None = None,
    turn_message: str = "",
) -> tuple[AutoDevResult, ReviewVerdict | None]:
    """Park the ticket on a failed fix invocation, persisting a diagnostics bundle.

    Reuses ``codex_review``'s category→reason map and transient-reason set so a
    timeout parks retry-eligible while a hard error parks for the operator, and
    writes the typed ``ExecutorFailure`` bundle under ``reviewer_role`` =
    ``fix-cycle-N`` (mirroring ``_persist_codex_role_diagnostics``).

    ``left_edits`` (#2633): the failed invocation left the worktree dirty. A
    retried REVIEW would then meet the clean-start refusal
    (``codex_fix_dirty_start``) before its first fix, so the park is never
    retry-eligible and its details say what the orchestrator must clean up.
    Since #2967 the caller restores the cycle-start tree first, so a verified
    restore yields ``left_edits=False`` and the transient reason stays
    retry-eligible; ``restore_note`` (the patch path, or why the restore did
    not complete) is appended to the headline.

    ``refined_reason`` (#4171, only ``codex_usage_limit``) replaces the
    category's reason when the restore left the tree clean; with edits left
    the park stays ``codex_error``. ``turn_message`` is codex's own redacted
    failure message, appended to the headline for every reason.

    Why: unlike ``_clean_exit``/``_park_fence_breach``, this function does
    NOT stamp a finalized ``review`` onto the returned ``verdict`` (#1705) —
    it never calls ``_finalize_review`` and has no ``cycle0_review``/
    ``open_findings`` in scope to build one from. Enriching it would need a
    signature change plus updates to both call sites in
    ``_run_fix_and_commit``, which exceeds #1705's one-line-stamp scope; the
    operator explicitly deferred it as a candidate fast-follow ticket rather
    than expanding that diff (see #1705 Decisions #2).
    """
    # Deferred import: cw.codex_fix_loop.commit imports this module at load
    # time (its _run_fix_and_commit parks through the builders here), so a
    # module-level import of commit from here would be circular.
    from cw.codex_fix_loop.commit import _build_fix_codex_argv

    if verdict is not None:
        _finalize_snapshot(verdict, session_id=session_id, cycle=snapshot.cycle)
    reason = _CATEGORY_TO_REASON[category]
    if refined_reason is not None and not left_edits:
        reason = refined_reason
    failure = build_executor_failure(
        category=category,
        executor_name="codex",
        session_id=session_id,
        # The effort pin (#1767) is threaded, not assumed: a
        # diagnostic argv that omits what actually ran would mislead the next
        # reader.
        argv=_build_fix_codex_argv(
            model=None,
            reasoning_effort=reasoning_effort,
        ),
        stdout_excerpt=stdout,
        stderr_excerpt=stderr,
        reviewer_role=f"fix-cycle-{cycle}",
        exit_code=exit_code,
    )
    persist_diagnostics_bundle(
        session_id=session_id, role_slug=f"fix-cycle-{cycle}", failure=failure
    )
    headline = f"codex fix cycle {cycle} failed ({reason})"
    if turn_message:
        # The notes below start with ". ", so a trailing period would double.
        headline = f"{headline}: {turn_message.rstrip('.')}"
    if left_edits:
        headline = (
            f"{headline}. The failed invocation left uncommitted edits in the "
            "worktree (`git status`); a retried REVIEW would refuse to start a "
            f"fix cycle on a dirty tree ({CODEX_FIX_DIRTY_START}), so inspect "
            "them, commit or discard them, then requeue REVIEW"
        )
    if restore_note:
        headline = f"{headline}. {restore_note}"
    detail = append_diagnostics_pointer(headline, session_id=session_id)
    transient = reason in _TRANSIENT_FAILURE_REASONS and not left_edits
    blocked = make_codex_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=reason,
        details=detail,
        retry_eligible=True if transient else None,
    )
    blocked = blocked.model_copy(
        update={
            "friction_highlights": _with_snapshot_pointer(
                blocked.friction_highlights, snapshot.pointer
            )
        }
    )
    return blocked, verdict


def _park_survivors(
    *,
    task: TicketTask,
    worktree: Path,
    session_id: str,
    reason: str,
    verdict: ReviewVerdict,
    open_findings: dict[_OpenFindingKey, AcceptedFinding],
    cycle0_review: Review,
    cycle_count: int,
    retry_eligible: bool | None,
    snapshot: _PersistedSnapshot,
    had_real_commit: bool,
    extra_details: str | None = None,
) -> tuple[AutoDevResult, ReviewVerdict]:
    """Park a still-blocking review (cap, budget, or divergence) with survivor detail.

    Builds the terminal ``Review`` and the survivor-only verdict, renders the
    verdict comment into ``Blocker.details`` (followed by *extra_details*, when
    given), and sets ``fix_loop_escalated`` on the health block when the cycle
    count reached the escalation threshold.

    Finalizes the persisted snapshot from the ORIGINAL *verdict* argument, not
    the ``survivors`` object rebuilt below: ``_survivors_only_verdict``'s update
    dict never touches ``rejected``/``rejected_must_fix``, so the two agree on
    the field #1763 is about, and the file on disk stays the one
    ``_persist_cycle_snapshot`` wrote rather than a loop-exit reconstruction.
    """
    _finalize_snapshot(verdict, session_id=session_id, cycle=snapshot.cycle)
    review = _finalize_review(
        cycle0_review=cycle0_review,
        final_verdict=verdict,
        open_findings=open_findings,
        cycle_count=cycle_count,
        had_real_commit=had_real_commit,
    )
    survivors = _survivors_only_verdict(verdict, open_findings, review)
    # Literal True: reached only after the fix loop has actually engaged
    # (survivors are cross-cycle-tracked open findings), so the fix loop
    # was, by construction, enabled for this run.
    details = render_verdict_comment(survivors, fix_loop_enabled=True)
    if extra_details:
        details = f"{details}\n\n{extra_details}"
    blocked = make_codex_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=reason,
        details=details,
        retry_eligible=retry_eligible,
    )
    health = blocked.health.model_copy(
        update={"fix_loop_escalated": cycle_count >= _ESCALATE_AT_CYCLE}
    )
    patched = blocked.model_copy(
        update={
            "review": review,
            "health": health,
            "friction_highlights": _with_snapshot_pointer(
                blocked.friction_highlights, snapshot.pointer
            ),
        }
    )
    return patched, survivors


def _held_exit(
    *,
    task: TicketTask,
    worktree: Path,
    session_id: str,
    verdict: ReviewVerdict,
    open_findings: dict[_OpenFindingKey, AcceptedFinding],
    cycle0_review: Review,
    cycle_count: int,
    snapshot: _PersistedSnapshot,
    had_real_commit: bool,
) -> tuple[AutoDevResult, ReviewVerdict]:
    """Park a loop that holds a decided-constraint contest or an evidence gap.

    Serves a contest (#2984, a whole-verdict park) and a converged loop that
    still holds evidence-gap findings (#3793): the gap is carried, not fixed,
    so the converged loop parks with the held findings rendered.

    A contest that first appears in a cycle-N re-review is held for the
    operator, never fixed, and must not be lost to a later delta re-review
    that stops re-raising it, so it exits here before the clean-exit check.
    No *extra_details*: :func:`_survivors_only_verdict` keeps ``accepted``, so
    the rendered comment already opens with the contest headline and carries
    the quoted decision, and any still-open earlier survivor renders as
    ``unresolved`` beside it.
    """
    return _park_survivors(
        task=task,
        worktree=worktree,
        session_id=session_id,
        reason=_REVIEW_OPERATOR_ACTIONABLE,
        verdict=verdict,
        open_findings=open_findings,
        cycle0_review=cycle0_review,
        cycle_count=cycle_count,
        retry_eligible=None,
        snapshot=snapshot,
        had_real_commit=had_real_commit,
    )


def _park_fence_breach(
    *,
    task: TicketTask,
    worktree: Path,
    session_id: str,
    cycle: int,
    breach: FenceBreach,
    cycle0_review: Review,
    open_findings: dict[_OpenFindingKey, AcceptedFinding],
    verdict: ReviewVerdict,
    snapshot: _PersistedSnapshot,
    had_real_commit: bool,
) -> tuple[AutoDevResult, ReviewVerdict]:
    """Park any guard-rejected fix cycle uncommitted (#2485, #2492, #2633).

    The one park for every guard: the scope fence, the revert guard, the
    sensitive-path scope violation, the dirty-start refusal, the staged-set
    mismatch, the hook failure, the growth budget and the constraint
    violation. Each guard renders its own :class:`FenceBreach`; this puts the
    breach's ``recovery_hint`` on the ``Blocker`` so the orchestrator is told
    where the rejected changes are and what to compare, instead of diffing
    the branch unaided (#2492). ``had_real_commit`` is the pre-this-cycle
    OR-across-cycles tracker (#1723): this cycle's own commit never landed.
    """
    return _park_uncommitted_cycle(
        task=task,
        worktree=worktree,
        session_id=session_id,
        cycle=cycle,
        reason=breach.reason,
        details=breach.details,
        recovery_hint=breach.recovery_hint,
        cycle0_review=cycle0_review,
        open_findings=open_findings,
        verdict=verdict,
        snapshot=snapshot,
        had_real_commit=had_real_commit,
    )


def _park_uncommitted_cycle(
    *,
    task: TicketTask,
    worktree: Path,
    session_id: str,
    cycle: int,
    reason: str,
    details: str,
    recovery_hint: str | None,
    cycle0_review: Review,
    open_findings: dict[_OpenFindingKey, AcceptedFinding],
    verdict: ReviewVerdict,
    snapshot: _PersistedSnapshot,
    had_real_commit: bool,
) -> tuple[AutoDevResult, ReviewVerdict]:
    """Shared body of the parks for a fix cycle whose changes were refused.

    ORDERING (#1763): the snapshot is finalized FIRST, from the verdict as
    persisted, because the rebind below replaces ``verdict.review`` with the
    loop's reconstructed cross-cycle ``Review``. Finalizing after the rebind
    would rewrite the on-disk file's ``review`` block with counts the
    intermediate persist never had.
    """
    _finalize_snapshot(verdict, session_id=session_id, cycle=snapshot.cycle)
    review = _finalize_review(
        cycle0_review=cycle0_review,
        final_verdict=verdict,
        open_findings=open_findings,
        cycle_count=cycle,
        had_real_commit=had_real_commit,
    )
    verdict = verdict.model_copy(update={"review": review})
    blocked = make_codex_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=reason,
        details=details,
        retry_eligible=None,
    )
    health = blocked.health.model_copy(
        update={"fix_loop_escalated": cycle >= _ESCALATE_AT_CYCLE}
    )
    update: dict[str, object] = {
        "review": review,
        "health": health,
        "friction_highlights": _with_snapshot_pointer(
            blocked.friction_highlights, snapshot.pointer
        ),
    }
    if recovery_hint is not None and blocked.blocker is not None:
        update["blocker"] = blocked.blocker.model_copy(
            update={"recovery_hint": recovery_hint}
        )
    return blocked.model_copy(update=update), verdict


def _clean_exit(
    result: AutoDevResult,
    verdict: ReviewVerdict,
    cycle0_review: Review,
    open_findings: dict[_OpenFindingKey, AcceptedFinding],
    cycle: int,
    snapshot: _PersistedSnapshot,
    session_id: str,
    had_real_commit: bool,
) -> tuple[AutoDevResult, ReviewVerdict]:
    """Return the clean-exit result with the terminal review + escalation patched.

    Stamps the finalized ``review`` onto the returned *verdict* too (not just
    the returned ``AutoDevResult``) — #1705 bug #2: without this, the
    ``ReviewVerdict`` that reaches ``render_verdict_comment`` at the
    executor's Step 4b still carries the terminal ``_rereview()`` pass's own
    ``fix_cycles_used=0``, numerically indistinguishable from a genuinely
    clean first pass.

    "Clean" is a pre-existing misnomer for one branch this function also
    serves: a cycle-N rereview that mechanically-rejects a MUST_FIX with zero
    other open findings arrives here already blocked
    (``codex_must_fix_mechanically_rejected``), because ``blocking`` is False
    while ``rejected_must_fix`` is not (#1714/#1729). That is exactly the case
    #1763's terminal marker exists for, so the snapshot is finalized here —
    BEFORE the ``verdict.review`` rebind below, for the same reason spelled out
    in :func:`_park_uncommitted_cycle`.
    """
    _finalize_snapshot(verdict, session_id=session_id, cycle=snapshot.cycle)
    review = _finalize_review(
        cycle0_review=cycle0_review,
        final_verdict=verdict,
        open_findings=open_findings,
        cycle_count=cycle,
        had_real_commit=had_real_commit,
    )
    verdict = verdict.model_copy(update={"review": review})
    health = _apply_escalation(result.health, cycle)
    patched = result.model_copy(
        update={
            "review": review,
            "health": health,
            "friction_highlights": _with_snapshot_pointer(
                result.friction_highlights, snapshot.pointer
            ),
        }
    )
    return patched, verdict


def _gap_roles(unread: UnreadFindings) -> str:
    """The failed role names of *unread* for park text and logs, or ``none``."""
    return ", ".join(unread.failed_roles) or "none"


def _coverage_gap_details(cycle0_unread: UnreadFindings, delta_gap: DeltaGap) -> str:
    """The partial park's details for whichever coverage gaps are present.

    The cycle-0 sentence (#2880) is unchanged when only cycle 0 has a gap; a
    re-review delta's gap (#2877) gets its own sentence, appended after the
    cycle-0 one when both are present.
    """
    cycles = ", ".join(str(cycle) for cycle in delta_gap.cycles)
    delta_tally = (
        f"(failed reviewer roles: {_gap_roles(delta_gap.unread)}; unreviewed "
        f"shards: {delta_gap.unread.unreviewed_shards})"
    )
    if not cycle0_unread.coverage_gap:
        return (
            f"codex review parked: the fix loop's re-review of cycle(s) {cycles} "
            f"left part of its delta unread {delta_tally}. A later cycle's "
            "re-review covers only the changes made after it and cannot stand in "
            "for it, so a clean re-review is not a clean review. Requeue REVIEW "
            "to re-review the whole diff."
        )
    details = (
        "codex review parked: cycle 0 left part of the diff unread "
        f"(failed reviewer roles: {_gap_roles(cycle0_unread)}; unreviewed shards: "
        f"{cycle0_unread.unreviewed_shards}). The fix loop's re-review "
        "covered only the delta since the last cycle and cannot stand in "
        "for it, so a clean re-review is not a clean review. Requeue "
        "REVIEW to re-review the whole diff."
    )
    if not delta_gap.coverage_gap:
        return details
    return (
        f"{details} Also, the re-review of cycle(s) {cycles} left part of its "
        f"delta unread {delta_tally}."
    )


def _log_coverage_gaps(
    cycle0_unread: UnreadFindings, delta_gap: DeltaGap, *, ticket_id: str, cycle: int
) -> None:
    """One WARNING per coverage gap present: cycle 0's (#2880), the deltas' (#2877)."""
    if cycle0_unread.coverage_gap:
        _log.warning(
            "codex_cycle0_coverage_gap ticket=%s cycle=%d failed_roles=%s "
            "unreviewed_shards=%d",
            ticket_id,
            cycle,
            _gap_roles(cycle0_unread),
            cycle0_unread.unreviewed_shards,
        )
    if delta_gap.coverage_gap:
        _log.warning(
            "codex_delta_coverage_gap ticket=%s cycle=%d delta_cycles=%s "
            "failed_roles=%s unreviewed_shards=%d",
            ticket_id,
            cycle,
            ",".join(str(gap_cycle) for gap_cycle in delta_gap.cycles),
            _gap_roles(delta_gap.unread),
            delta_gap.unread.unreviewed_shards,
        )


def _refuse_unread_coverage(
    exit_result: tuple[AutoDevResult, ReviewVerdict],
    cycle0_unread: UnreadFindings,
    *,
    task: TicketTask,
    worktree: Path,
    cycle: int,
    delta_gap: DeltaGap = NO_DELTA_GAP,
) -> tuple[AutoDevResult, ReviewVerdict | None]:
    """Never report a clean loop exit over an unread part of the diff (#2880).

    A fix cycle's re-review covers only the delta since the last cycle, so a
    clean one cannot stand in for the part of the diff cycle 0 never read (a
    failed reviewer role or an unreviewed shard), nor for the part of an
    earlier cycle's sharded delta that re-review never read (*delta_gap*,
    #2877). *exit_result* is returned unchanged (the same object) when
    neither gap is present or when it is already blocked (the
    mechanically-rejected MUST_FIX case :func:`_clean_exit` documents).
    Otherwise it is replaced by a ``CODEX_REVIEW_PARTIAL`` park that keeps the
    clean exit's ``review``, snapshot pointer and escalation health, with
    ``retry_eligible=None`` (a failed role carries no cause, so transience is
    unknowable here) and no verdict, so no all-clear comment is posted over a
    park (the #2354 precedent).
    """
    clean, _verdict = exit_result
    if clean.blocker is not None or not (
        cycle0_unread.coverage_gap or delta_gap.coverage_gap
    ):
        return exit_result
    _log_coverage_gaps(cycle0_unread, delta_gap, ticket_id=task.ticket_id, cycle=cycle)
    blocked = make_codex_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=CODEX_REVIEW_PARTIAL,
        details=_coverage_gap_details(cycle0_unread, delta_gap),
        retry_eligible=None,
    )
    patched = blocked.model_copy(
        update={
            "review": clean.review,
            "health": _apply_escalation(blocked.health, cycle),
            "friction_highlights": clean.friction_highlights,
        }
    )
    return patched, None
