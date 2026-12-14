"""The codex PLAN stage's exits: the park, the completion and their helpers.

Split out of :mod:`cw.codex_plan._run` (#3464) so the run's flow stays one
readable module. :func:`_park` writes the draft and renders the park comment
after advisory stations; :func:`_complete` runs the binding stations, writes
``.cw/plan.md`` and records the plan's decisions. :class:`_Run` (the run's
steps) stays in ``_run.py`` and is named here only for typing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.codex_plan._plan_rules import PLAN_RULE_LIST_VERSION
from cw.codex_plan._post import PlanCommentKind, render_park_comment
from cw.codex_plan._result import (
    DECISIONS_NOT_RECORDED_PREFIX,
    PLAN_BLOCKED,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_NO_OP,
    STAGE_PLAN_GENERATED,
    STAGE_PLAN_REVIEWED,
    STAGE_SCAN_COMPLETE,
    PlanDraftError,
    backup_plan_md,
    clean_plan_text,
    draft_body,
    draft_fingerprint_on_disk,
    existing_plan_md_fingerprint,
    plan_md_replaced_token,
    stamp_plan_result,
    write_plan_draft,
    write_plan_md,
)
from cw.codex_plan._stations import (
    PLAN_REVIEWER,
    StationBlock,
    StationsOutcome,
    run_plan_stations,
    stamp_markers,
)
from cw.codex_review import CODEX_ERROR
from cw.dev_queue.lifecycle import _plan_body_signoff_ok
from cw.dev_queue.operator_constraints import record_plan_constraints
from cw.exceptions import CwError
from cw.models import OrchestratorEventType, Stage
from cw.plan_decisions import parse_plan_decisions
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH, compute_plan_draft_fingerprint
from cw.plan_ledger import (
    FindingKind,
    LedgerUntrustedError,
    ReviewedFinding,
    complete_lineage,
    record_station_review,
)
from cw.stage_verification.plan_gates import (
    CODEX_PLAN_ARTIFACT_MISSING,
    check_artifact,
    check_plan_files,
    check_scope_tier,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_plan._run import _Run
    from cw.stage_verification.plan_gates import ApprovalCheck, GateFailure

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Exit:
    """What a run ends with: the result, and the comment to post (if any).

    *kind* picks the comment's marker prefix (``plan-``, ``park-`` or
    ``blocking-``); a blocked exit with no comment ignores it.
    """

    result: AutoDevResult
    post_text: str | None = None
    artifact_path: Path | None = None
    kind: PlanCommentKind = "plan"


if TYPE_CHECKING:
    #: The revision cycle hook :func:`_complete` takes: the plan text and
    #: stations outcome to continue with, or an exit of its own.
    ReviseCycle = Callable[
        [_Run, AutoDevResult, str, StationsOutcome],
        tuple[str, StationsOutcome] | _Exit,
    ]


def _gate(result: AutoDevResult, plan_text: str) -> GateFailure | None:
    if result.status in {PLAN_NO_OP, PLAN_BLOCKED}:
        return None
    failure = check_artifact(plan_text)
    if failure is not None:
        return failure
    return check_plan_files(plan_text) or check_scope_tier(plan_text, result.scope.tier)


def _with_friction(result: AutoDevResult, tokens: list[str]) -> AutoDevResult:
    if not tokens:
        return result
    return result.model_copy(
        update={"friction_highlights": [*result.friction_highlights, *tokens]}
    )


def _with_station_record(exit_: _Exit, stations: StationsOutcome) -> _Exit:
    """*exit_* with the stations' record-only friction tokens appended (#4246)."""
    return replace(exit_, result=_with_friction(exit_.result, stations.friction()))


def _bound(
    run: _Run, result: AutoDevResult, *, bind_draft: bool = True
) -> AutoDevResult:
    """*result* with its fingerprint bound to the on-disk draft."""
    return stamp_plan_result(
        result.model_dump(mode="json"),
        ticket_id=run.task.ticket_id,
        worktree=run.worktree,
        bind_draft=bind_draft,
        resolution_evidence=result.resolution_evidence,
    )


def _write_draft_best_effort(run: _Run, plan_text: str) -> str | None:
    """Write the draft; its on-disk fingerprint, or ``None`` when not written."""
    try:
        write_plan_draft(run.worktree, plan_text, book=run.book.block)
    except PlanDraftError:
        raise
    except OSError:
        _log.warning("codex plan draft not written ticket=%s", run.task.ticket_id)
        return None
    return draft_fingerprint_on_disk(run.worktree)


def _blocked_with_draft(
    run: _Run,
    reason: str,
    details: str,
    *,
    fingerprint: str | None,
    retry_eligible: bool = False,
) -> _Exit:
    """A blocked exit after the stations ran, carrying the draft's fingerprint."""
    return run.blocked(
        STAGE_PLAN_REVIEWED,
        reason,
        details,
        retry_eligible=retry_eligible,
        plan_draft_fingerprint=fingerprint,
    )


def _run_stations(run: _Run, plan_text: str, *, binding: bool) -> StationsOutcome:
    """Both stations over *plan_text*, guarded as the run's ticket (#4249)."""
    return run_plan_stations(
        runner=run.runner,
        worktree=run.worktree,
        plan_text=plan_text,
        model=run.model,
        reasoning_effort=run.reasoning_effort,
        session_id=run.sid,
        binding=binding,
        owner=run.owner,
    )


def _advisory_refusal(
    run: _Run, stations: StationsOutcome, fingerprint: str | None
) -> _Exit | None:
    """The blocked exit for an advisory run the read-only guard refused.

    An advisory outcome blocks only on a guard refusal (#4249): the exit is
    blocked with the guard's reason and details, non-retryable, and posts no
    park comment.
    """
    if stations.block is None:
        return None
    block = stations.block
    exit_ = _blocked_with_draft(
        run,
        block.reason,
        block.details,
        fingerprint=fingerprint,
        retry_eligible=block.retry_eligible,
    )
    return _with_station_record(exit_, stations)


def _record_decisions(run: _Run, plan_text: str) -> str | None:
    """Record the plan's decisions on the row; a friction token on any shortfall."""
    if run.task.stage != Stage.PLAN:
        return None
    decisions = parse_plan_decisions(plan_text)
    if not decisions:
        return None
    try:
        outcome = record_plan_constraints(
            run.task.ticket_id, run.client.name, decisions, bounded=True
        )
    except (CwError, OSError) as exc:
        return f"{DECISIONS_NOT_RECORDED_PREFIX}{exc}"
    if outcome["unrecorded"]:
        reason = outcome["unrecorded_reason"] or "size cap"
        return f"{DECISIONS_NOT_RECORDED_PREFIX}{reason}"
    return None


def _not_recorded(run: _Run, exc: Exception) -> None:
    """Log and record a ledger write that did not happen; the stage goes on."""
    _log.warning(
        "plan ledger not recorded ticket_id=%s client=%s error=%s",
        run.task.ticket_id,
        run.client.name,
        type(exc).__name__,
    )
    run.ledger_friction.append(f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}{type(exc).__name__}")


def _reviewed_findings(stations: StationsOutcome) -> list[ReviewedFinding]:
    """The Plan Reviewer's findings, with P2's classification when it ran.

    ``assessments[i]`` classifies ``reviewer_findings[i]`` (#4246): both come
    from the one Plan Reviewer document, one to one.
    """
    if not stations.assessments:
        return [ReviewedFinding(finding=f) for f in stations.reviewer_findings]
    return [
        ReviewedFinding(
            finding=finding,
            kind=FindingKind(assessment.kind),
            effective_severity=assessment.effective_severity,
            rule_id=assessment.rule_id,
            rule_list_version=PLAN_RULE_LIST_VERSION,
        )
        for finding, assessment in zip(
            stations.reviewer_findings, stations.assessments, strict=True
        )
    ]


def _ledger_stations(
    run: _Run, plan_text: str, stations: StationsOutcome
) -> StationsOutcome:
    """Record this run's Plan Reviewer outcome in the findings ledger (#4245).

    An untrusted ledger fails closed: the outcome comes back blocked
    ``codex_error`` (not retry-eligible). Any other refusal or failure (a
    cap, an OSError, a lock timeout, a stale compare-and-set) is a WARNING
    and a friction token, and the outcome is returned unchanged.
    """
    if not stations.plan_reviewed and not stations.reviewer_findings:
        return stations
    try:
        record_station_review(
            run.client,
            run.task.ticket_id,
            station=PLAN_REVIEWER,
            plan_text=plan_text,
            draft_fingerprint=compute_plan_draft_fingerprint(draft_body(plan_text)),
            findings=_reviewed_findings(stations),
            reviewed=stations.plan_reviewed,
        )
    except LedgerUntrustedError as exc:
        _log.warning(
            "plan ledger untrusted ticket_id=%s client=%s reason=%s",
            run.task.ticket_id,
            run.client.name,
            exc.reason,
        )
        block = StationBlock(
            CODEX_ERROR, f"plan ledger untrusted: {exc.reason}", retry_eligible=False
        )
        return replace(stations, block=block)
    except (CwError, OSError) as exc:
        _not_recorded(run, exc)
    return stations


def _close_ledger(run: _Run) -> None:
    """Complete the ledger's lineage once the plan is published (#4245).

    The plan is already on disk, so any failure is a friction token only.
    """
    try:
        complete_lineage(run.client, run.task.ticket_id)
    except (CwError, OSError) as exc:
        _not_recorded(run, exc)


def _advisory_stations(
    run: _Run, plan_text: str, prior: StationsOutcome | None = None
) -> StationsOutcome:
    """The advisory stations, ledgered before *prior*'s records are carried."""
    stations = _ledger_stations(
        run, plan_text, _run_stations(run, plan_text, binding=False)
    )
    return stations if prior is None else stations.carrying(prior)


def _park(
    run: _Run,
    plan_text: str,
    check: ApprovalCheck,
    *,
    prior: StationsOutcome | None = None,
) -> _Exit:
    """A park exit: write the draft, run advisory stations, render the comment.

    *prior* (a revision cycle's first stations outcome) has its records
    carried onto this exit's friction ahead of the advisory run's own.
    """
    draft_fingerprint = _write_draft_best_effort(run, plan_text)
    result = _bound(run, check.result, bind_draft=draft_fingerprint is not None)
    stations = _advisory_stations(run, plan_text, prior)
    refused = _advisory_refusal(run, stations, draft_fingerprint)
    if refused is not None:
        return refused
    comment = render_park_comment(
        ticket_id=run.task.ticket_id,
        client_name=run.client.name,
        result=result,
        draft_body=clean_plan_text(plan_text),
        approved_fingerprint=run.task.plan_approved_fingerprint,
        advisory_findings=stations.findings,
        mismatch=check.mismatch is not None,
    )
    exit_ = _Exit(result, comment, run.worktree / PLAN_DRAFT_RELATIVE_PATH, "park")
    return _with_station_record(exit_, stations)


def _consolidated_block(
    run: _Run,
    plan_text: str,
    check: ApprovalCheck,
    *,
    reason: str,
    details: str,
    note: str,
) -> _Exit:
    """A capped or stub-blocked round: blocked, through the consolidated park.

    Writes the draft, runs the advisory stations and posts the park comment
    (``park-`` marker) with *note*, exactly as a park does, but the result is
    blocked *reason* (retry-eligible) and its one ``stage.errored`` names
    ``s1_ambiguity_scan_complete``.
    """
    draft_fingerprint = _write_draft_best_effort(run, plan_text)
    parked = _bound(run, check.result, bind_draft=draft_fingerprint is not None)
    stations = _advisory_stations(run, plan_text)
    refused = _advisory_refusal(run, stations, draft_fingerprint)
    if refused is not None:
        return refused
    comment = render_park_comment(
        ticket_id=run.task.ticket_id,
        client_name=run.client.name,
        result=parked,
        draft_body=clean_plan_text(plan_text),
        approved_fingerprint=run.task.plan_approved_fingerprint,
        advisory_findings=stations.findings,
        mismatch=check.mismatch is not None,
        note=note,
    )
    exit_ = run.blocked(
        STAGE_SCAN_COMPLETE,
        reason,
        details,
        retry_eligible=True,
        plan_draft_fingerprint=draft_fingerprint,
    )
    result = _with_friction(
        exit_.result, [*check.result.friction_highlights, *stations.friction()]
    )
    return _Exit(result, comment, run.worktree / PLAN_DRAFT_RELATIVE_PATH, "park")


def binding_stations(run: _Run, plan_text: str) -> StationsOutcome:
    """Run both stations over *plan_text*, binding (the first block stops).

    The outcome is ledgered (#4245) before it is returned, so an untrusted
    ledger comes back as a ``codex_error`` block with no ``must_fix``, which
    starts no revision turn.
    """
    return _ledger_stations(run, plan_text, _run_stations(run, plan_text, binding=True))


def _complete(
    run: _Run,
    result: AutoDevResult,
    plan_text: str,
    *,
    revise: ReviseCycle | None = None,
) -> _Exit:
    """A completing exit: binding stations, the stamped plan, the decisions.

    *revise* (#3464) is the revision cycle a station block goes through
    first (``None``: no cycle); it returns the plan text and stations outcome
    to continue with, or an exit of its own. An existing ``.cw/plan.md`` (the
    normal state after a regress into PLAN) is replaced only once both
    stations are clean and both markers verify; it is snapshotted first and
    the replacement is audited as a friction token (#3498).

    Every exit carries the stations' record-only friction (#4246); an exit
    the revision cycle returns already carries its own.
    """
    stations = binding_stations(run, plan_text)
    if stations.block is not None and revise is not None:
        cycle = revise(run, result, plan_text, stations)
        if isinstance(cycle, _Exit):
            return cycle
        plan_text, stations = cycle
    return _with_station_record(
        _publish_reviewed_plan(run, result, plan_text, stations), stations
    )


def _publish_reviewed_plan(
    run: _Run, result: AutoDevResult, plan_text: str, stations: StationsOutcome
) -> _Exit:
    """After the stations: block on theirs, else stamp and write ``.cw/plan.md``."""
    if stations.block is not None:
        block = stations.block
        return _blocked_with_draft(
            run,
            block.reason,
            block.details,
            fingerprint=_write_draft_best_effort(run, plan_text),
            retry_eligible=block.retry_eligible,
        )
    marked = stamp_markers(clean_plan_text(plan_text), today=datetime.now(UTC).date())
    if not _plan_body_signoff_ok(marked):
        return _blocked_with_draft(
            run,
            CODEX_PLAN_ARTIFACT_MISSING,
            "stamped plan does not carry both sign-off markers",
            fingerprint=_write_draft_best_effort(run, plan_text),
        )
    old_fingerprint = existing_plan_md_fingerprint(run.worktree)
    backup_ok = False
    fingerprint: str | None = None
    try:
        write_plan_draft(run.worktree, plan_text, book=run.book.block)
        fingerprint = draft_fingerprint_on_disk(run.worktree)
        result = _bound(run, result)
        if old_fingerprint is not None:
            backup_ok = backup_plan_md(run.worktree)
        plan_path = write_plan_md(run.worktree, marked)
        written = plan_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _blocked_with_draft(
            run,
            CODEX_PLAN_ARTIFACT_MISSING,
            f".cw/plan.md: {exc}",
            fingerprint=fingerprint,
        )
    if not _plan_body_signoff_ok(written):
        return _blocked_with_draft(
            run,
            CODEX_PLAN_ARTIFACT_MISSING,
            ".cw/plan.md does not carry both sign-off markers",
            fingerprint=fingerprint,
        )
    _close_ledger(run)
    run.emit(
        OrchestratorEventType.STAGE_ENTERED,
        STAGE_PLAN_REVIEWED,
        prev_stage=STAGE_PLAN_GENERATED,
    )
    try:
        (run.worktree / PLAN_DRAFT_RELATIVE_PATH).unlink(missing_ok=True)
    except OSError:
        _log.warning(
            "codex plan draft cleanup failed ticket=%s",
            run.task.ticket_id,
            exc_info=True,
        )
    tokens = _replacement_friction(old_fingerprint, marked, backup_ok=backup_ok)
    token = _record_decisions(run, written)
    result = _with_friction(result, [*tokens, *([token] if token else [])])
    return _Exit(result, marked, plan_path)


def _replacement_friction(
    old_fingerprint: str | None, marked: str, *, backup_ok: bool
) -> list[str]:
    """The ``plan_md_replaced`` token when a prior ``.cw/plan.md`` was replaced."""
    if old_fingerprint is None:
        return []
    new_fingerprint = compute_plan_draft_fingerprint(marked)
    return [
        plan_md_replaced_token(old_fingerprint, new_fingerprint, backup_ok=backup_ok)
    ]
