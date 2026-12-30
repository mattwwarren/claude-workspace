"""Converge-to-clean gate for the codex REVIEW lane (#2791).

Under ``review.convergence: clean`` the finalize ``verify-tip`` check needs a
converged ledger at ``<worktree>/.cw/review-convergence.json``. The codex lane
keeps its own fix loop (``run_review_with_fix_loop``), so this gate is what
writes that ledger: the detached ``cw codex run`` driver records the clean
codex loop round, then runs the independent Claude confirm round
(:func:`cw.claude_review.run_claude_review`) and records it too.

Two entry points, both called from
``cw.codex_background._review_and_confirm``:

- :func:`resume_pending_confirm` runs BEFORE the codex loop. A ledger already
  ``awaiting_confirm`` at HEAD (a requeue after a Claude outage) skips the
  loop and goes straight to the confirm. Every other ledger state returns
  ``None`` and the loop runs.
- :func:`apply_clean_confirm` runs AFTER the loop (and after the unpushed-HEAD
  guard). It returns the result unchanged for a blocking-mode client, a
  blocked result or a missing verdict, so blocking mode never reads or writes
  a ledger.

The loop backend ("ran on") is the constant :data:`cw.models.CODEX_BACKEND`:
nothing else reaches this module. The confirm backend is
``resolve_confirm_backend(client.review.confirm_backend, CODEX_BACKEND)``:
unset or ``claude`` runs Claude, explicit ``codex`` is not independent and
``none`` opts out (both converge on the clean loop round alone).

Failure handling, all typed:

- Claude unreachable (binary missing, every role a backend error, or the call
  raised): ``record_confirm_failure`` and the ledger's
  ``confirm_backend_unavailable`` blocker (an ``agent_block`` once escalated).
- A round that could not complete on a healthy backend (partial,
  unparseable, discarded findings, timeout, an exhausted wall-clock budget,
  a worktree the reviewer mutated): the synthesized ``codex_*`` result,
  unchanged, with nothing recorded, so the ledger stays ``awaiting_confirm``.
- Any ledger, git or file step that fails after a completed codex review:
  ``codex_convergence_ledger_error`` (retry-eligible), keeping the codex review
  and verdict. These never reach the review thread's PENDING-revert handler.
"""

from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from cw._git import capture_head_sha
from cw.auto_dev_result import AutoDevResult, Blocker
from cw.auto_dev_result.schema._vocab import REVIEW_NOT_CONVERGING_BLOCKER_REASON
from cw.claude_review import (
    CLAUDE_BACKEND_DETAILS_PREFIX,
    CLAUDE_REVIEWER_LABEL,
    CONFIRM_SESSION_ID_PREFIX,
    _which_claude,
    run_claude_review,
)
from cw.codex_clean_held import held_stop_blocker
from cw.codex_engine_confirm import engine_confirm_park, pending_lines
from cw.codex_engine_defers import engine_defer_findings, record_codex_engine_defers
from cw.codex_review import (
    CODEX_CONVERGENCE_LEDGER_ERROR,
    CODEX_MUST_FIX_FINDINGS,
    CODEX_REVIEWER_LABEL,
    STAGE3_REVIEW,
    make_codex_blocked,
    render_verdict_comment,
)
from cw.codex_review_debt import file_codex_deferrals
from cw.codex_round_basis import derive_codex_round_basis
from cw.dispatch_state import ExecutorBlockedMarker, save_executor_blocked_marker
from cw.exceptions import CwError
from cw.models import CODEX_BACKEND, resolve_base_branch
from cw.review_convergence import (
    CONFIRM_CAUSE_BACKEND_ERROR,
    CONFIRM_CAUSE_BINARY_MISSING,
    CONFIRM_CAUSE_CRASH,
    DECISION_CLEAN,
    DECISION_STOP_CONFIRM_ESCALATED,
    DECISION_STOP_OPERATOR_ACTION,
    LEDGER_RELATIVE_PATH,
    LEDGER_STATUS_AWAITING_CONFIRM,
    LEDGER_STATUS_CONVERGED,
    LEDGER_STATUS_STOPPED,
    STOP_DECISIONS,
    bind_confirm_verdict,
    confirm_blocker_fragment,
    decide_confirm_verdict,
    engine_pass_precedes,
    friction_lines,
    from_verdict,
    frozen_counts_from_verdict,
    ledger_transaction,
    load_ledger,
    one_line,
    outstanding_held,
    reconcile_for_init,
    record_confirm_failure,
    record_round,
    resolve_confirm_backend,
    resolve_diff_base,
    save_ledger,
    save_round_verdict,
    sentinel_review_fragment,
    shard_tally_from_verdict,
    stop_summary,
    suppress_settled,
    unread_from_verdict,
    verdict_ran_engine,
    verify_diff_base,
)
from cw.ticket_snapshot import DEFAULT_SNAPSHOT_CONTEXT
from cw.tolerated_paths import tolerated_paths

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.claude_review import ClaudeReviewRound, ClaudeRunner
    from cw.models import ClientConfig, TicketTask
    from cw.review_convergence import ConvergenceLedger, ResolvedBackend, RoundReport
    from cw.review_findings import ReviewVerdict
    from cw.ticket_snapshot import SnapshotContext

_log = logging.getLogger(__name__)

#: Every ledger, git or file failure the gate turns into a typed park.
#: ``ConvergenceError`` is a ``CwError``; a pydantic ``ValidationError`` (a
#: corrupt ledger) is a ``ValueError``.
_BOOKKEEPING_ERRORS = (
    OSError,
    CwError,
    ValueError,
    subprocess.CalledProcessError,
    subprocess.TimeoutExpired,
)

#: The convergence keys merged into ``result.review``. The rest of
#: :func:`sentinel_review_fragment` (``fix_cycles_used``, the frozen counts)
#: would overwrite the codex lane's own figures, so it is never merged.
_CONVERGENCE_KEYS = (
    "convergence_mode",
    "rounds_run",
    "converged",
    "final_round_clean_sha",
    "confirm_backend",
)

#: Rationale stamped on a confirm round's SHOULD_FIX findings: like the codex
#: lane's own loop, SHOULD_FIX never gates, so the ledger settles it as defer.
CONFIRM_DEFER_RATIONALE = (
    "SHOULD_FIX from the Claude confirm round; non-gating on the codex lane"
)
#: The same rationale for a codex fix-loop round's SHOULD_FIX findings (#2816).
LOOP_DEFER_RATIONALE = (
    "SHOULD_FIX from the codex loop review; non-gating on the codex lane"
)

#: Friction-token prefixes, defined once for the producers here and the
#: consumers in :mod:`cw.codex_loop_rounds`.
LEDGER_RESET_FRICTION_PREFIX = "convergence_ledger_reset:"
BOOKKEEPING_FAILED_FRICTION_PREFIX = "convergence_bookkeeping_failed:"


class CleanConfirmOutcome(NamedTuple):
    """The gate's answer: the result to persist, its verdict, and its label.

    ``reviewer_label`` titles the Step 4b comment and the unparseable
    artifact, so a Claude-built result is never posted under a Codex header. It
    is presentation only: ``fix_loop_footer`` is the typed switch for the
    "codex fix loop available" wording, true only for a codex-built verdict.
    """

    result: AutoDevResult
    verdict: ReviewVerdict | None
    reviewer_label: str
    fix_loop_footer: bool


@dataclass
class _Gate:
    """One gate run: its identity, the Claude seam, and what it has touched."""

    task: TicketTask
    worktree: Path
    client: ClientConfig
    sid: str
    runner: ClaudeRunner
    deadline: float | None
    #: How the confirm round obtains the ticket snapshot (#3712).
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT
    ledger: ConvergenceLedger | None = None
    tokens: list[str] = field(default_factory=list)
    #: The reconcile changed the ledger's confirm choice to the client's
    #: current one, so an ``awaiting_confirm`` ledger is not resumed as-is.
    confirm_refreshed: bool = False
    #: One line per MUST_FIX/SHOULD_FIX finding of a completed Claude round
    #: that is not yet persisted to the ledger: a bookkeeping failure in that
    #: window parks with these in ``details`` rather than losing them.
    pending_findings: list[str] = field(default_factory=list)

    @property
    def ledger_path(self) -> Path:
        return self.worktree / LEDGER_RELATIVE_PATH


def _now() -> str:
    """ISO-8601 UTC, the format ``cw review converge`` stamps."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fork_point(gate: _Gate) -> str:
    """``git merge-base origin/<default> HEAD``, the prose's derivation.

    On this lane the live merge-base is both the ledger's identity key and its
    diff base (#2800), so the pin :func:`_pinned` records equals it.
    """
    return resolve_diff_base(gate.worktree, resolve_base_branch(gate.client, gate.task))


def _pinned(gate: _Gate, ledger: ConvergenceLedger) -> ConvergenceLedger:
    """*ledger* with ``diff_base`` set to the live merge-base, persisted (#2800).

    Unchanged (and not written) when the pin already matches. Otherwise the
    pinned copy is saved with one atomic ``save_ledger`` before it is used, so
    a legacy ledger loaded straight off disk is back-filled on disk, not only
    in memory. Called only on paths that already write the ledger; a converged
    or stopped ledger returns before it, so a terminal ledger is never
    rewritten.
    """
    fork_point = _fork_point(gate)
    if ledger.diff_base == fork_point:
        gate.ledger = ledger
        return ledger
    pinned = ledger.model_copy(update={"diff_base": fork_point})
    save_ledger(gate.ledger_path, pinned)
    gate.ledger = pinned
    return pinned


def _resolved_confirm(client: ClientConfig) -> ResolvedBackend:
    return resolve_confirm_backend(client.review.confirm_backend, CODEX_BACKEND)


def _confirm_choice_differs(
    ledger: ConvergenceLedger, resolved: ResolvedBackend
) -> bool:
    """The client's current confirm choice is not the one stamped on *ledger*."""
    return (
        ledger.confirm_backend != resolved.name
        or ledger.confirm_not_independent != resolved.not_independent
    )


def _load_reconciled_ledger(gate: _Gate, head: str) -> ConvergenceLedger:
    """The existing ledger reconciled exactly as ``converge init`` would."""
    existing = load_ledger(gate.ledger_path)
    fork_point = _fork_point(gate)
    client = gate.client
    max_cycles = client.review.effective_max_cycles
    resolved = _resolved_confirm(client)
    reconciled = reconcile_for_init(
        existing,
        worktree=gate.worktree,
        ticket_id=gate.task.ticket_id,
        fork_point=fork_point,
        head_sha=head,
        max_cycles=max_cycles,
        loop_backend=CODEX_BACKEND,
        confirm=resolved,
        now=_now(),
    )
    if reconciled.reset_reason is not None:
        _log.info(
            "clean-mode ledger reset ticket=%s client=%s reason=%s",
            gate.task.ticket_id,
            client.name,
            reconciled.reset_reason,
        )
        gate.tokens.append(f"{LEDGER_RESET_FRICTION_PREFIX} {reconciled.reset_reason}")
    ledger = reconciled.ledger
    # Judge the ledger as found: reconcile restamps loop_backend to codex (#4231),
    # which would hide a ledger no codex round ever touched. A reset ledger is
    # fresh, so only a kept one can be foreign.
    if (
        reconciled.reset_reason is None
        and existing is not None
        and not existing.ran_loop_backend(CODEX_BACKEND)
    ):
        msg = (
            f"foreign convergence ledger: {LEDGER_RELATIVE_PATH} was written by "
            f"loop backend {existing.loop_backend!r}, not {CODEX_BACKEND!r}; move "
            "it aside, then requeue the ticket at the review stage "
            f"(cw dev-queue requeue {gate.task.ticket_id} -c {client.name} "
            "--stage review)"
        )
        raise CwError(msg)
    gate.ledger = ledger
    gate.confirm_refreshed = existing is not None and _confirm_choice_differs(
        existing, resolved
    )
    return ledger


def _record_loop_round(
    gate: _Gate, ledger: ConvergenceLedger, verdict: ReviewVerdict
) -> tuple[ConvergenceLedger, RoundReport]:
    """Record the clean codex loop round and save it before the confirm runs.

    Saving here is what makes the requeue-resume real: a crash or an outage
    during the confirm leaves ``awaiting_confirm`` on disk. A sharded cycle 0
    (#2867) keeps its shard tally.
    """
    shard_count, shards_reviewed = shard_tally_from_verdict(verdict)
    # #3636: an engine-only pass whose gating findings are all deferrable SHOULD_FIX
    # settles them on the ledger (and the row, below). Any other pass stays [].
    findings = engine_defer_findings(verdict, LOOP_DEFER_RATIONALE)
    prior = ledger
    ledger, report = record_round(
        ledger,
        kind="loop",
        backend=CODEX_BACKEND,
        reviewed_sha=verdict.reviewed_sha,
        findings=findings,
        roster=[record.reviewer_role for record in verdict.agents_run],
        now=_now(),
        unread=unread_from_verdict(verdict),
        frozen=frozen_counts_from_verdict(verdict),
        shard_count=shard_count,
        shards_reviewed=shards_reviewed,
        engine=verdict_ran_engine(verdict),
        engine_review=verdict.engine_review,
        basis=derive_codex_round_basis(ledger, verdict, worktree=gate.worktree),
    )
    if findings:
        # File before the row and the ledger commit (#3137): a re-run dedupes by
        # key. ``prior`` is the PRE-record ledger, as file_codex_deferrals expects.
        file_codex_deferrals(
            task=gate.task,
            client=gate.client,
            worktree=gate.worktree,
            sid=gate.sid,
            findings=findings,
            ledger=prior,
            round_number=report.round,
            now=_now(),
        )
        record_codex_engine_defers(
            task=gate.task,
            client=gate.client,
            head=verdict.reviewed_sha,
            findings=findings,
            engine=True,
        )
    save_ledger(gate.ledger_path, ledger)
    gate.ledger = ledger
    return ledger, report


def _finish(gate: _Gate, result: AutoDevResult, *, park: bool) -> AutoDevResult:
    """Merge the convergence fields and the friction, then re-validate.

    A *park* never reports ``converged`` (the ledger may be converged while
    the result still parks on a bookkeeping failure).
    """
    ledger = gate.ledger
    update: dict[str, object]
    if ledger is None:
        resolved = _resolved_confirm(gate.client)
        update = {
            "convergence_mode": "clean",
            "converged": False,
            "confirm_backend": resolved.name,
        }
    else:
        fragment = sentinel_review_fragment(ledger)
        update = {key: fragment[key] for key in _CONVERGENCE_KEYS}
        update["rounds_run"] = len(ledger.rounds) or None
    if park:
        update["converged"] = False
        update["final_round_clean_sha"] = None
    friction = [
        *result.friction_highlights,
        *(friction_lines(ledger) if ledger is not None else []),
        *gate.tokens,
    ]
    merged = result.model_copy(
        update={
            "review": result.review.model_copy(update=update),
            "friction_highlights": friction,
        }
    )
    return AutoDevResult.model_validate(merged.model_dump(mode="json"))


def _parked(
    gate: _Gate, base: CleanConfirmOutcome | None, blocker: Blocker
) -> CleanConfirmOutcome:
    """A park carrying *blocker*, keeping *base*'s review and verdict.

    *base* is the completed codex review on the loop path, and ``None`` on the
    pre-loop resume path before any review completed in this run.
    """
    blocked = make_codex_blocked(
        ticket_id=gate.task.ticket_id,
        worktree=gate.worktree,
        reason=blocker.reason,
        details=blocker.details,
        retry_eligible=blocker.retry_eligible,
    )
    update: dict[str, object] = {"blocker": blocker}
    if base is not None:
        update["review"] = base.result.review
    result = _finish(gate, blocked.model_copy(update=update), park=True)
    return _carried(result, base)


def _carried(
    result: AutoDevResult, base: CleanConfirmOutcome | None
) -> CleanConfirmOutcome:
    """*result* labeled like *base*, or as a Claude-built one when there is none."""
    if base is None:
        return CleanConfirmOutcome(
            result=result,
            verdict=None,
            reviewer_label=CLAUDE_REVIEWER_LABEL,
            fix_loop_footer=False,
        )
    return CleanConfirmOutcome(
        result=result,
        verdict=base.verdict,
        reviewer_label=base.reviewer_label,
        fix_loop_footer=base.fix_loop_footer,
    )


def _ledger_error_outcome(
    gate: _Gate, base: CleanConfirmOutcome | None, exc: Exception
) -> CleanConfirmOutcome:
    _log.exception(
        "convergence bookkeeping failed after a completed review ticket=%s "
        "client=%s session=%s",
        gate.task.ticket_id,
        gate.client.name,
        gate.sid,
    )
    gate.tokens.append(f"{BOOKKEEPING_FAILED_FRICTION_PREFIX} {type(exc).__name__}")
    details = f"{type(exc).__name__}: {one_line(str(exc))}"
    if gate.pending_findings:
        lost = "\n".join(f"- {line}" for line in gate.pending_findings)
        details += f"\n\nClaude confirm findings not persisted to the ledger:\n{lost}"
    blocker = Blocker(
        stage=STAGE3_REVIEW,
        reason=CODEX_CONVERGENCE_LEDGER_ERROR,
        details=details,
        retry_eligible=True,
    )
    try:
        return _parked(gate, base, blocker)
    except ValueError:
        # The failure being reported may itself have come from _finish
        # (friction, sentinel fragment, result validation); building the park
        # through it again would escape to the thread-level PENDING revert.
        # Fall back to the bare blocker over the base review, with no _finish.
        _log.exception(
            "convergence park could not be finalized ticket=%s client=%s session=%s",
            gate.task.ticket_id,
            gate.client.name,
            gate.sid,
        )
        blocked = make_codex_blocked(
            ticket_id=gate.task.ticket_id,
            worktree=gate.worktree,
            reason=blocker.reason,
            details=blocker.details,
            retry_eligible=blocker.retry_eligible,
        )
        review = (
            base.result.review if base is not None else blocked.review
        ).model_copy(update={"convergence_mode": "clean", "converged": False})
        return _carried(blocked.model_copy(update={"review": review}), base)


def _converged_outcome(gate: _Gate, base: CleanConfirmOutcome) -> CleanConfirmOutcome:
    ledger = gate.ledger
    _log.info(
        "clean-mode converged ticket=%s client=%s rounds_run=%s "
        "confirm_backend=%s sha=%s",
        gate.task.ticket_id,
        gate.client.name,
        len(ledger.rounds) if ledger is not None else 0,
        ledger.confirm_backend if ledger is not None else None,
        ledger.last_clean_sha if ledger is not None else None,
    )
    return _carried(_finish(gate, base.result, park=False), base)


def stop_details(ledger: ConvergenceLedger) -> str:
    """``convergence ledger stopped (<reason>); release: <hint>`` for *ledger*.

    The ``review_not_converging`` details of a stopped ledger, shared by the
    post-loop gate and the per-cycle loop recorder (#2816).
    """
    summary = stop_summary(ledger) or {}
    reason = summary.get("reason") or ledger.stop_reason
    return (
        f"convergence ledger stopped ({reason}); release: "
        f"{summary.get('release_hint', '')}"
    )


def _stopped_outcome(
    gate: _Gate, ledger: ConvergenceLedger, base: CleanConfirmOutcome
) -> CleanConfirmOutcome:
    """A terminal stop at this tip: park ``review_not_converging``, record nothing."""
    blocker = Blocker(
        stage=STAGE3_REVIEW,
        reason=REVIEW_NOT_CONVERGING_BLOCKER_REASON,
        details=stop_details(ledger),
        retry_eligible=False,
    )
    return _parked(gate, base, blocker)


def _unavailable_outcome(
    gate: _Gate,
    ledger: ConvergenceLedger,
    base: CleanConfirmOutcome | None,
    *,
    cause: str,
    detail: str,
) -> CleanConfirmOutcome:
    """Claude unreachable: count the outage and park on the ledger's blocker."""
    ledger, report = record_confirm_failure(
        ledger, cause=cause, detail=one_line(detail), now=_now()
    )
    save_ledger(gate.ledger_path, ledger)
    gate.ledger = ledger
    _log.warning(
        "confirm backend unavailable ticket=%s client=%s session=%s cause=%s "
        "decision=%s",
        gate.task.ticket_id,
        gate.client.name,
        gate.sid,
        cause,
        report.decision,
    )
    gate.tokens.append(f"clean_confirm_backend_unavailable: cause={cause}")
    fragment = confirm_blocker_fragment(
        ledger,
        escalated=report.decision == DECISION_STOP_CONFIRM_ESCALATED,
        client=gate.client.name,
    )
    fragment["details"] = f"{CLAUDE_BACKEND_DETAILS_PREFIX}{fragment['details']}"
    return _parked(gate, base, Blocker.model_validate(fragment))


def _record_confirm_round(
    gate: _Gate,
    ledger: ConvergenceLedger,
    base: CleanConfirmOutcome | None,
    round_: ClaudeReviewRound,
    claude_verdict: ReviewVerdict,
) -> CleanConfirmOutcome:
    """Record the Claude round, persist its verdict, then converge or park.

    The verdict file is written first (the ledger names the round), then the
    ledger. A clean round converges on *base* (the codex result on the loop
    path, the Claude result on the resume path). A dirty one parks with the
    Claude ``codex_must_fix_findings`` result; a ``stop_*`` decision appends
    the ledger's release hint to its details.
    """
    decided = decide_confirm_verdict(claude_verdict, ledger, CONFIRM_DEFER_RATIONALE)
    # The paid round has returned: keep its findings reachable if bookkeeping
    # fails before they reach the ledger (see _ledger_error_outcome).
    gate.pending_findings = pending_lines(claude_verdict)
    for line in gate.pending_findings:
        _log.info(
            "claude confirm finding ticket=%s client=%s session=%s %s",
            gate.task.ticket_id,
            gate.client.name,
            gate.sid,
            line,
        )
    findings, unread = from_verdict(decided)
    # record_round rebinds ``ledger`` to the post-record ledger, so keep the
    # pre-record one for the filing filter (#3137).
    prior = ledger
    ledger, report = record_round(
        ledger,
        kind="confirm",
        backend=ledger.confirm_backend,
        reviewed_sha=claude_verdict.reviewed_sha,
        findings=findings,
        roster=[record.reviewer_role for record in claude_verdict.agents_run],
        now=_now(),
        unread=unread,
    )
    file_codex_deferrals(
        task=gate.task,
        client=gate.client,
        worktree=gate.worktree,
        sid=gate.sid,
        findings=findings,
        ledger=prior,
        round_number=report.round,
        now=_now(),
    )
    persisted = decided if engine_pass_precedes(prior) else claude_verdict
    ledger = bind_confirm_verdict(ledger, report.round, persisted)
    with ledger_transaction(gate.ledger_path) as locked:
        if load_ledger(locked) != prior:
            msg = "convergence ledger changed during confirmation; nothing recorded"
            raise CwError(msg)
        save_round_verdict(locked, report.round, persisted)
        save_ledger(locked, ledger)
    gate.pending_findings = []
    gate.ledger = ledger
    claude = CleanConfirmOutcome(
        result=round_.result,
        verdict=claude_verdict,
        reviewer_label=CLAUDE_REVIEWER_LABEL,
        fix_loop_footer=False,
    )
    if report.decision == DECISION_CLEAN:
        return _converged_outcome(gate, base or claude)
    result = round_.result
    blocker = result.blocker
    if blocker is None:
        # ``run_claude_review`` sees reviewer labels before the coordinating
        # adjudication signal. If the accepted action list keeps this round
        # dirty, preserve that decision in the executor result as well; a
        # clean ``stage_complete`` result cannot carry a dirty ledger.
        blocked = make_codex_blocked(
            ticket_id=gate.task.ticket_id,
            worktree=gate.worktree,
            reason=CODEX_MUST_FIX_FINDINGS,
            details=render_verdict_comment(
                decided,
                fix_loop_enabled=False,
                reviewer_label=CLAUDE_REVIEWER_LABEL,
            ),
        )
        result = blocked.model_copy(update={"review": result.review})
        blocker = result.blocker
    if blocker is not None and report.decision in STOP_DECISIONS:
        summary = stop_summary(ledger) or {}
        hinted = blocker.model_copy(
            update={
                "details": (
                    f"{blocker.details}\n\nconvergence ledger stopped "
                    f"({report.reason}); release: {summary.get('release_hint', '')}"
                )
            }
        )
        result = result.model_copy(update={"blocker": hinted})
    result = engine_confirm_park(result, report, ledger, gate.task, gate.client)
    return CleanConfirmOutcome(
        result=_finish(gate, result, park=True),
        verdict=claude_verdict,
        reviewer_label=CLAUDE_REVIEWER_LABEL,
        fix_loop_footer=False,
    )


def _settled_against(
    ledger: ConvergenceLedger,
) -> Callable[[ReviewVerdict], ReviewVerdict]:
    """The Claude round's ``suppress_settled`` seam for *ledger*.

    The Claude-native prose runs ``converge suppress`` before
    ``record-round``; this is the same step for the codex lane, applied before
    the round's result is synthesized. A finding the ledger already settled
    (adjudication or ``operator-settle``) is stamped ``rejected``/``deferred``,
    so a confirm that only resurfaces settled findings yields a blocker-free
    result to match the clean decision the engine records. The adjudications
    are not needed: the stamp carries the stored outcome and rationale.
    """

    def _suppress(verdict: ReviewVerdict) -> ReviewVerdict:
        suppressed, _adjudications = suppress_settled(ledger, verdict)
        return suppressed

    return _suppress


def _remaining_budget(gate: _Gate) -> int | None:
    """Seconds left of the thread's single deadline (``None``: no deadline)."""
    if gate.deadline is None:
        return None
    remaining = int(gate.deadline - time.monotonic())
    if remaining <= 0:
        _log.warning(
            "confirm skipped: wall-clock budget exhausted ticket=%s client=%s "
            "session=%s",
            gate.task.ticket_id,
            gate.client.name,
            gate.sid,
        )
        return 0
    return remaining


def _healthy_failure_outcome(
    gate: _Gate, round_: ClaudeReviewRound
) -> CleanConfirmOutcome:
    """The round could not complete on a healthy backend: return it unchanged.

    Nothing is recorded and no outage is counted, so the ledger stays
    ``awaiting_confirm`` and a requeue resumes at the confirm. Covers a
    partial or unparseable round, discarded findings, a timeout, an exhausted
    budget and a reviewer that mutated the worktree (G4).
    """
    blocker = round_.result.blocker
    _log.warning(
        "confirm round failed on a healthy backend ticket=%s client=%s "
        "session=%s reason=%s",
        gate.task.ticket_id,
        gate.client.name,
        gate.sid,
        blocker.reason if blocker is not None else None,
    )
    return CleanConfirmOutcome(
        result=round_.result,
        verdict=round_.verdict,
        reviewer_label=CLAUDE_REVIEWER_LABEL,
        fix_loop_footer=False,
    )


def _run_confirm(
    gate: _Gate, ledger: ConvergenceLedger, base: CleanConfirmOutcome | None
) -> CleanConfirmOutcome:
    """Run the Claude confirm on an ``awaiting_confirm`` ledger and record it.

    The pinned ``diff_base`` is verified first (#2800), before the start log
    and the executor-blocked marker, so a pin that fails verification leaves
    no half-started confirm visible: its ``CwError`` reaches the caller's
    bookkeeping handler and parks as ``codex_convergence_ledger_error``.
    """
    client = gate.client
    diff_base = verify_diff_base(
        gate.worktree, ledger.diff_base, resolve_base_branch(client, gate.task)
    )
    _log.info(
        "clean-mode confirm starting ticket=%s client=%s session=%s "
        "confirm_backend=%s sha=%s",
        gate.task.ticket_id,
        client.name,
        gate.sid,
        ledger.confirm_backend,
        ledger.awaiting_confirm_sha,
    )
    save_executor_blocked_marker(
        ExecutorBlockedMarker(
            client=client.name,
            ticket_id=gate.task.ticket_id,
            executor="claude",
            reviewer_role="confirm",
            started_at=datetime.now(UTC),
            session_id=gate.sid,
        )
    )
    if _which_claude() is None:
        return _unavailable_outcome(
            gate,
            ledger,
            base,
            cause=CONFIRM_CAUSE_BINARY_MISSING,
            detail="claude executable not found on PATH",
        )
    try:
        round_ = run_claude_review(
            runner=gate.runner,
            task=gate.task,
            worktree=gate.worktree,
            # stays on client.default_branch: review config is the trust root.
            default_branch=client.default_branch,
            base_branch=resolve_base_branch(client, gate.task),
            base_ref=diff_base,
            model=client.worker_model,
            wall_clock_budget_seconds=_remaining_budget(gate),
            session_id=f"{CONFIRM_SESSION_ID_PREFIX}{gate.sid}",
            settled_suppression=_settled_against(ledger),
            snapshots=gate.snapshots,
            tolerated=tolerated_paths(client),
        )
    except (OSError, CwError) as exc:
        return _unavailable_outcome(
            gate,
            ledger,
            base,
            cause=CONFIRM_CAUSE_CRASH,
            detail=f"{type(exc).__name__}: {exc}",
        )
    blocker = round_.result.blocker
    if round_.backend_down:
        # blocker.details already starts with the backend prefix;
        # _unavailable_outcome adds it to the park details exactly once.
        detail = (
            blocker.details.removeprefix(CLAUDE_BACKEND_DETAILS_PREFIX)
            if blocker is not None
            else "no reviewer document"
        )
        return _unavailable_outcome(
            gate, ledger, base, cause=CONFIRM_CAUSE_BACKEND_ERROR, detail=detail
        )
    if round_.verdict is None or (
        blocker is not None and blocker.reason != CODEX_MUST_FIX_FINDINGS
    ):
        return _healthy_failure_outcome(gate, round_)
    return _record_confirm_round(gate, ledger, base, round_, round_.verdict)


def _gate_after_loop(
    gate: _Gate, base: CleanConfirmOutcome, verdict: ReviewVerdict
) -> CleanConfirmOutcome:
    """The ledger-state table (plan step 5), after a clean codex loop."""
    head = capture_head_sha(gate.worktree)
    if verdict.reviewed_sha != head:
        msg = (
            f"the codex verdict reviewed {verdict.reviewed_sha} but HEAD is {head}; "
            "a converged ledger must name the sha that was reviewed"
        )
        raise CwError(msg)
    ledger = _load_reconciled_ledger(gate, head)
    if ledger.status == LEDGER_STATUS_CONVERGED:
        # reconcile_ledger_for_init demotes a converged ledger whose HEAD
        # moved, so this is the idempotent last_clean_sha == HEAD row.
        return _converged_outcome(gate, base)
    if ledger.status == LEDGER_STATUS_STOPPED:
        return _stopped_outcome(gate, ledger, base)
    ledger = _pinned(gate, ledger)
    if (
        ledger.status != LEDGER_STATUS_AWAITING_CONFIRM
        or ledger.awaiting_confirm_sha != head
        or gate.confirm_refreshed
    ):
        ledger, report = _record_loop_round(gate, ledger, verdict)
        if report.decision == DECISION_CLEAN:
            return _converged_outcome(gate, base)
        if _is_held_stop(ledger, report.decision):
            return _parked(gate, base, held_stop_blocker(ledger))
    return _run_confirm(gate, ledger, base)


def _is_held_stop(ledger: ConvergenceLedger, decision: str) -> bool:
    """Whether a stop names only carried evidence gaps (#3823), not a contest.

    A contest or #1817 stop that happens to coexist with held memory keeps its
    own ``_run_confirm`` disposition: every stop identity must be a held gap.
    """
    if decision != DECISION_STOP_OPERATOR_ACTION:
        return False
    held = {entry.identity for entry in outstanding_held(ledger)}
    return bool(held) and all(identity in held for identity in ledger.stop_identities)


def apply_clean_confirm(
    *,
    task: TicketTask,
    worktree: Path,
    client: ClientConfig,
    sid: str,
    runner: ClaudeRunner,
    deadline: float | None,
    result: AutoDevResult,
    verdict: ReviewVerdict | None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
) -> CleanConfirmOutcome:
    """Record the codex loop round and run the confirm (clean-mode clients only).

    Returns *result* and *verdict* unchanged, labeled Codex, for a
    blocking-mode client, a blocked *result* or a missing *verdict*: no ledger
    is read or written on those paths. *deadline* is the review thread's
    ``time.monotonic()`` deadline (``None``: no wall-clock budget). *snapshots*
    reaches the confirm round's review pass unchanged.
    """
    base = CleanConfirmOutcome(
        result=result,
        verdict=verdict,
        reviewer_label=CODEX_REVIEWER_LABEL,
        fix_loop_footer=True,
    )
    if not client.review.is_clean or result.blocker is not None or verdict is None:
        return base
    gate = _Gate(
        task=task,
        worktree=worktree,
        client=client,
        sid=sid,
        runner=runner,
        deadline=deadline,
        snapshots=snapshots,
    )
    try:
        return _gate_after_loop(gate, base, verdict)
    except _BOOKKEEPING_ERRORS as exc:
        return _ledger_error_outcome(gate, base, exc)


def _resumable(
    ledger: ConvergenceLedger | None, task: TicketTask, head: str, fork_point: str
) -> bool:
    return (
        ledger is not None
        and ledger.ticket_id == task.ticket_id
        and ledger.fork_point == fork_point
        and ledger.loop_backend == CODEX_BACKEND
        and ledger.status == LEDGER_STATUS_AWAITING_CONFIRM
        and ledger.awaiting_confirm_sha == head
    )


def resume_pending_confirm(
    *,
    task: TicketTask,
    worktree: Path,
    client: ClientConfig,
    sid: str,
    runner: ClaudeRunner,
    deadline: float | None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
) -> CleanConfirmOutcome | None:
    """Run only the confirm when the ledger already awaits one at HEAD.

    ``None`` (run the codex loop) for a blocking-mode client, a missing or
    unreadable ledger, another ticket or fork point, another status, or an
    ``awaiting_confirm`` sha that is not HEAD. After a dirty Claude confirm the
    ledger is no longer ``awaiting_confirm``, so a requeue re-runs the loop.
    """
    if not client.review.is_clean:
        return None
    gate = _Gate(
        task=task,
        worktree=worktree,
        client=client,
        sid=sid,
        runner=runner,
        deadline=deadline,
        snapshots=snapshots,
    )
    try:
        head = capture_head_sha(worktree)
        ledger = load_ledger(gate.ledger_path)
        fork_point = _fork_point(gate)
    except _BOOKKEEPING_ERRORS:
        _log.warning(
            "clean-mode confirm resume: ledger state unreadable, running the "
            "codex loop ticket=%s client=%s",
            task.ticket_id,
            client.name,
            exc_info=True,
        )
        return None
    if ledger is None or not _resumable(ledger, task, head, fork_point):
        return None
    if _confirm_choice_differs(ledger, _resolved_confirm(client)):
        # The operator changed review.confirm_backend after the ledger was
        # created (typically an opt-out after an outage). The stamped choice
        # must not run a claude -p call the client no longer consents to: let
        # the codex loop run, and the post-loop gate reconciles the ledger to
        # the current choice and converges or confirms accordingly.
        _log.info(
            "clean-mode confirm resume: confirm_backend changed since the "
            "ledger was created, running the codex loop ticket=%s client=%s",
            task.ticket_id,
            client.name,
        )
        return None
    _log.info(
        "clean-mode confirm resume: skipping codex fix loop ticket=%s client=%s "
        "head=%s",
        task.ticket_id,
        client.name,
        head,
    )
    gate.ledger = ledger
    gate.tokens.append("clean_confirm_resumed")
    try:
        ledger = _pinned(gate, ledger)
        return _run_confirm(gate, ledger, None)
    except _BOOKKEEPING_ERRORS as exc:
        return _ledger_error_outcome(gate, None, exc)
