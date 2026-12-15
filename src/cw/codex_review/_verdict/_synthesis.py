"""Consolidation of reviewer documents into a typed :class:`AutoDevResult`.

Owns the disposition table — which of the blocked/empty-diff/
review_pending_approval/stage_complete outcomes a pass lands on, and in which
precedence order — plus the two
suppression seams (operator voids, cross-round adjudications) applied between
consolidation and that table, and the codex-subsystem blocked-result
constructor every park here goes through.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw._git import git_output, run_git
from cw.auto_dev_result import (
    EMPTY_DIFF_BLOCKER_REASON,
    REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON,
    SCOPE_TIER_LARGE,
    AutoDevResult,
    Blocker,
    Health,
    Scope,
)
from cw.auto_dev_result.schema._vocab import EMPTY_DIFF_STATUS
from cw.blocked_result import BLOCKED_RESULT_SCHEMA_VERSION, make_blocked, resolve_tier
from cw.codex_review._const import (
    _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS,
    _CODEX_IMPL_BLOCKED_NEXT_ACTIONS,
    _CODEX_PLAN_BLOCKED_NEXT_ACTIONS,
    _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS,
    CODEX_ERROR,
    CODEX_MUST_FIX_FINDINGS,
    CODEX_MUST_FIX_MECHANICALLY_REJECTED,
    CODEX_REVIEW_PARTIAL,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS,
    CODEX_REVIEWER_LABEL,
    CODEX_USAGE_LIMIT,
    STAGE1_PLAN,
    STAGE2_IMPL,
    STAGE3_REVIEW,
    STAGE4A_MERGE_GATE,
    STAGE4B_PR_CREATE,
    STAGE5_POST_CREATE,
    is_fix_cycle_commit_subject,
)
from cw.codex_review._context import _load_ticket_context
from cw.codex_review._verdict._health import (
    _derive_health,
    _format_degraded_document_highlights,
    _format_failures_detail,
    _has_transient_failure,
)
from cw.codex_review._verdict._render import render_verdict_comment
from cw.plan_files import (
    parse_plan_files_modified,
    parse_plan_scope_tier,
    resolve_review_scope_tier,
)
from cw.read_only_guard import READ_ONLY_ROLE_WROTE, SNAPSHOT_FAILED
from cw.review_adjudication import apply_voided_suppression
from cw.review_finding_dispositions import suppress_adjudicated_findings
from cw.review_findings import (
    consolidate_verdict,
    has_held_findings,
    stamp_held_findings,
)
from cw.worktree import compute_branch_diff_scope

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.auto_dev_result import StageReached
    from cw.codex_review._capability import _CodexFilesystemCapability
    from cw.models import TicketTask
    from cw.review_adjudication import VoidedFinding
    from cw.review_finding_dispositions import FindingDisposition
    from cw.review_findings import (
        AgentSpecStatus,
        CapturedDiff,
        RejectedFinding,
        ReviewConfigStatus,
        ReviewerFindingsDocument,
        ReviewerRunFailure,
        ReviewerRunMetrics,
        ReviewVerdict,
    )
    from cw.review_markers import RefusedDisposition

_log = logging.getLogger(__name__)

# #2767: the clean tail found no tier source (no plan marker, no scope_hint,
# unmeasurable diff). Module-private: this module is its only producer, and the
# same string is the Claude review's reason for the same shape
# (``auto-dev-review.md``).
_SCOPE_TIER_UNRESOLVABLE = "scope_tier_unresolvable"

# #2984: a decided-constraint contest parks with the existing documented
# reason (KNOWN_BLOCKER_REASONS), the one the Claude-native lane's Step 3c
# operator-action override already uses; no new blocker vocabulary.
_REVIEW_OPERATOR_ACTIONABLE = REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON


def _with_capability(
    verdict: ReviewVerdict, capability: _CodexFilesystemCapability | None
) -> ReviewVerdict:
    """Return *verdict* with the probed capability mode recorded on it (#1709).

    ``consolidate_verdict`` is executor-neutral and knows nothing about codex
    sandboxes, so the two fields are stamped on afterwards rather than threaded
    through it. ``None`` in, unchanged verdict out — a caller that never probed
    must not be reported as having run in some mode.
    """
    if capability is None:
        return verdict
    return verdict.model_copy(
        update={
            "capability_mode": "capable" if capability.capable else "degraded",
            "capability_reason": capability.reason,
        }
    )


def _with_agent_spec_status(
    verdict: ReviewVerdict, agent_spec_status: list[AgentSpecStatus] | None
) -> ReviewVerdict:
    """Return *verdict* with the per-role agent-spec resolution stamped on it.

    Same shape and same reason as :func:`_with_capability` (#1773):
    ``consolidate_verdict`` is executor-neutral and knows nothing about where
    ``.claude/agents/`` lives, so the record is stamped on afterwards. ``None``
    in, unchanged verdict out — a caller that resolved no specs must not be
    reported as having found none.
    """
    if agent_spec_status is None:
        return verdict
    return verdict.model_copy(update={"agent_spec_status": agent_spec_status})


def _with_review_config(
    verdict: ReviewVerdict, review_config: ReviewConfigStatus | None
) -> ReviewVerdict:
    """Return *verdict* with the review-configuration provenance stamped on it.

    Same shape and same reason as :func:`_with_agent_spec_status` (#3038):
    ``consolidate_verdict`` knows nothing about where the repository's review
    configuration was read from, so the record is stamped on afterwards. ``None``
    in, unchanged verdict out: a path that never resolved configuration must not
    be reported as having found none.
    """
    if review_config is None:
        return verdict
    return verdict.model_copy(update={"review_config": review_config})


_BLOCKED_NEXT_ACTIONS_BY_STAGE: dict[StageReached, list[str]] = {
    STAGE1_PLAN: _CODEX_PLAN_BLOCKED_NEXT_ACTIONS,
    STAGE2_IMPL: _CODEX_IMPL_BLOCKED_NEXT_ACTIONS,
    STAGE4A_MERGE_GATE: _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS,
    STAGE4B_PR_CREATE: _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS,
    STAGE5_POST_CREATE: _CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS,
}


def make_codex_blocked(
    *,
    ticket_id: str,
    worktree: Path,
    reason: str,
    details: str = "",
    retry_eligible: bool | None = None,
    retry_delay_seconds: int | None = None,
    stage_reached: StageReached = STAGE3_REVIEW,
) -> AutoDevResult:
    """Codex-subsystem-owned blocked-result constructor (#1842).

    Thin wrapper around ``cw.blocked_result.make_blocked()`` that permanently
    bakes in ``next_actions=_CODEX_REVIEW_BLOCKED_NEXT_ACTIONS`` — every
    Codex-subsystem call site uses this instead of raw ``make_blocked()``
    so a new Codex-subsystem call site inherits the correct label by
    construction. Deliberately no ``next_actions`` parameter here: the label
    is derived from *stage_reached* instead (#3060), so a codex PLAN failure
    (``stage1_plan``) carries ``_CODEX_PLAN_BLOCKED_NEXT_ACTIONS``, a codex
    IMPL failure (``stage2_impl``, #3061) ``_CODEX_IMPL_BLOCKED_NEXT_ACTIONS``,
    a codex FINALIZE failure (``stage4a_merge_gate``, ``stage4b_pr_create``,
    ``stage5_post_create``, #3062) ``_CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS``,
    and every other stage keeps the review label, with no call site able to
    mislabel it.
    """
    next_actions = _BLOCKED_NEXT_ACTIONS_BY_STAGE.get(
        stage_reached, _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS
    )
    return make_blocked(
        ticket_id=ticket_id,
        worktree=worktree,
        reason=reason,
        details=details,
        retry_eligible=retry_eligible,
        retry_delay_seconds=retry_delay_seconds,
        stage_reached=stage_reached,
        next_actions=list(next_actions),
    )


def _verdict_block_reason(verdict: ReviewVerdict) -> str | None:
    """The blocked reason *verdict*'s own contents demand, or ``None``.

    The three dispositions that park on what the review FOUND — as opposed to
    how the roster ran — in their load-bearing precedence order. All three
    construct a byte-identical ``make_codex_blocked`` carrying the rendered
    verdict comment, so only the reason varies and only that is returned here;
    see :func:`synthesize_codex_review_result`'s docstring for why each one
    sits where it does.

    ``None`` means the verdict itself is clean and the caller falls through to
    the roster-shaped and empty-diff branches below it.

    A decided-constraint contest (#2984) is checked FIRST, before
    ``blocking``: a verdict holding a contested MUST_FIX parks whole as
    ``review_operator_actionable`` even beside an unmarked MUST_FIX, so no fix
    cycle builds on a decision the operator has not yet seen contested.

    An evidence-gap hold (#3793) parks only when nothing unmarked is still
    blocking, so a reproduced MUST_FIX beside a gap keeps routing to repair
    (``CODEX_MUST_FIX_FINDINGS``); a verdict whose only hold is a gap parks
    here. The gap check sits before the mechanically-rejected and
    discarded-findings reasons so the operator sees the hold.
    """
    if has_held_findings(verdict, "decision_contest"):
        return _REVIEW_OPERATOR_ACTIONABLE
    if verdict.blocking:
        return CODEX_MUST_FIX_FINDINGS
    if has_held_findings(verdict, "evidence_gap"):
        return _REVIEW_OPERATOR_ACTIONABLE
    if verdict.rejected_must_fix:
        return CODEX_MUST_FIX_MECHANICALLY_REJECTED
    if verdict.run_failures_with_should_fix_discards:
        return CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS
    return None


def _empty_diff_recovery_hint(worktree: Path, default_branch: str) -> str:
    """Say what a measured-empty branch diff most likely means (#2492).

    An empty net diff over a branch that HAS commits means a later commit
    undid an earlier one, and a codex fix-cycle commit is the usual suspect —
    so its sha and the pre-fix-cycle commit are named, sparing the operator a
    manual ``git diff``/API dig. A branch with no commits never got IMPL's
    work at all. Never raises: an unreadable log degrades to a generic hint.
    """
    upstream = f"origin/{default_branch}"
    log = run_git(
        ["log", "--format=%h %s", f"{upstream}..HEAD"],
        cwd=worktree,
        capture_output=True,
    )
    if log.returncode != 0:
        return f"Inspect the branch's commits with `git log -p {upstream}..HEAD`."
    commits = [line.split(" ", 1) for line in log.stdout.splitlines() if line]
    if not commits:
        return (
            f"The branch has no commits ahead of {upstream}: IMPL never "
            "committed its work. Requeue the ticket at IMPL."
        )
    hint = (
        f"The branch carries {len(commits)} commit(s) whose net diff is "
        "empty, so a later commit reverted an earlier one. Inspect them with "
        f"`git log --stat {upstream}..HEAD`."
    )
    fix_shas = [
        parts[0]
        for parts in commits
        if len(parts) > 1 and is_fix_cycle_commit_subject(parts[1])
    ]
    if fix_shas:
        # git log lists newest first, so the last entry is the earliest.
        earliest = fix_shas[-1]
        hint += (
            f" Codex fix-cycle commit(s) {', '.join(fix_shas)} are the likeliest "
            f"cause; the pre-fix-cycle branch state is {earliest}~1 "
            f"(compare with `git diff {earliest}~1 HEAD`)."
        )
    return hint


def _empty_diff_result(
    *,
    task: TicketTask,
    worktree: Path,
    branch: str,
    default_branch: str,
    verdict: ReviewVerdict,
) -> AutoDevResult:
    """The ``empty_diff_blocked`` result for a clean pass over a 0/0 diff (#1870).

    ``Scope.tier`` keeps the hint-only :func:`~cw.blocked_result.resolve_tier`:
    the result blocks whatever the tier is, so nothing ships on it (#2767
    classifies this call site non-ship-path).
    """
    return AutoDevResult(
        schema_version=BLOCKED_RESULT_SCHEMA_VERSION,
        ticket_id=task.ticket_id,
        status=EMPTY_DIFF_STATUS,
        stage_reached=STAGE3_REVIEW,
        scope=Scope(
            tier=resolve_tier(task.scope_hint),
            files=0,
            lines_estimate=0,
            lines_actual=0,
            forbidden_touched=False,
        ),
        plan_source="none",
        branch=branch,
        fork_point_sha=None,
        commits=[],
        # The real verdict rides along unchanged: agents_run and the finding
        # counts describe reviewers that genuinely ran, and zeroing them
        # would misreport the review as never having happened.
        review=verdict.review,
        # Not _derive_health(documents): those documents reviewed nothing, so
        # a PROCEED derived from them would vouch for an empty branch.
        health=Health(
            lowest_agent_confidence="MEDIUM",
            any_incomplete_risk=True,
            recommendation="EXIT_FOR_HUMAN_REVIEW",
        ),
        blocker=Blocker(
            stage=STAGE3_REVIEW,
            reason=EMPTY_DIFF_BLOCKER_REASON,
            details=(
                f"Branch {branch} measures an empty diff against "
                f"origin/{default_branch} (0 files, 0 lines) -- "
                "nothing to review."
            ),
            recovery_hint=_empty_diff_recovery_hint(worktree, default_branch),
        ),
        worktree_path=str(worktree),
    )


def _tier_unresolvable_result(
    *,
    task: TicketTask,
    worktree: Path,
    plan_text: str | None,
    default_branch: str,
    verdict: ReviewVerdict,
) -> AutoDevResult:
    """Block a clean pass whose scope tier has no source (#2767).

    Reached only when the plan carries no ``**Scope tier:**`` marker, the row
    has no ``small``/``large`` ``scope_hint`` and the branch diff could not be
    measured. Defaulting to small here would let a large ticket skip its
    review approval gate, so the pass blocks instead. ``scope.tier`` is the
    schema's required concrete value, not a resolved tier. Retry-eligible: the
    fix is a tier source, after which the same review can run again.
    """
    plan_marker = parse_plan_scope_tier(plan_text) if plan_text is not None else None
    _log.warning(
        "scope_tier_unresolvable: ticket=%s worktree=%s no tier source "
        "(plan_marker=%s scope_hint=%r measured=%s; origin/%s)",
        task.ticket_id,
        worktree,
        plan_marker,
        task.scope_hint,
        None,  # measured: None by construction, a measurement always resolves
        default_branch,
    )
    blocked = make_codex_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=_SCOPE_TIER_UNRESOLVABLE,
        details=(
            "The review was clean but its scope tier has no source: "
            ".cw/plan.md carries no **Scope tier:** marker, the row has no "
            "scope_hint, and the branch could not be measured against "
            f"origin/{default_branch}. Refusing to default to small."
        ),
        retry_eligible=True,
    )
    recovery_hint = (
        "Add a `**Scope tier:** small` or `**Scope tier:** large` line to "
        f".cw/plan.md, set the row's scope_hint, or restore origin/{default_branch} "
        f"in the worktree, then run `cw dev-queue requeue {task.ticket_id} "
        f"-c {task.client} --stage review`."
    )
    blocker = blocked.blocker
    return blocked.model_copy(
        update={
            "review": verdict.review,
            "blocker": (
                blocker.model_copy(update={"recovery_hint": recovery_hint})
                if blocker is not None
                else None
            ),
        }
    )


def _no_review_result(
    *,
    task: TicketTask,
    worktree: Path,
    documents: list[ReviewerFindingsDocument],
    failures: list[ReviewerRunFailure],
    session_id: str,
) -> AutoDevResult | None:
    """The verdict-less block, or ``None`` when the round can be synthesized.

    A role the read-only guard refused (#4249) outranks every document: the
    round blocks ``read_only_role_wrote``, non-retryable, with that failure's
    detail only (role, HEAD change, paths). A role that hit the codex usage
    limit (#4171) blocks ``codex_usage_limit``, retryable, whatever documents
    other roles wrote. Otherwise zero documents block
    ``CODEX_REVIEW_UNPARSEABLE`` with the failures folded into the details.
    """
    refused = next(
        (failure for failure in failures if failure.reason == READ_ONLY_ROLE_WROTE),
        None,
    )
    if refused is not None:
        return make_codex_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=READ_ONLY_ROLE_WROTE,
            details=refused.detail,
            retry_eligible=False,
        )
    snapshot_failed = next(
        (
            failure
            for failure in failures
            if failure.reason
            == CODEX_ERROR  # A sharded round prefixes the detail with its shard number.
            and failure.detail.endswith(SNAPSHOT_FAILED)
        ),
        None,
    )
    if snapshot_failed is not None:
        return make_codex_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=CODEX_ERROR,
            details=SNAPSHOT_FAILED,
        )
    if any(failure.reason == CODEX_USAGE_LIMIT for failure in failures):
        # #4171: a usage limit discards the whole round, documents included;
        # a partial or unparseable verdict would park the row for an operator
        # when the hold and requeue re-run it once the limit resets.
        return make_codex_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=CODEX_USAGE_LIMIT,
            details=_format_failures_detail(failures, session_id=session_id),
            retry_eligible=True,
        )
    if documents:
        return None
    return make_codex_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        details=_format_failures_detail(failures, session_id=session_id),
        retry_eligible=_has_transient_failure(failures) or None,
    )


def synthesize_codex_review_result(
    *,
    task: TicketTask,
    worktree: Path,
    documents: list[ReviewerFindingsDocument],
    failures: list[ReviewerRunFailure],
    diff: CapturedDiff,
    reviewed_sha: str,
    session_id: str,
    default_branch: str,
    fix_loop_enabled: bool,
    metrics_by_role: dict[str, ReviewerRunMetrics] | None = None,
    capability: _CodexFilesystemCapability | None = None,
    agent_spec_status: list[AgentSpecStatus] | None = None,
    review_config: ReviewConfigStatus | None = None,
    voided_findings: list[VoidedFinding] | None = None,
    finding_dispositions: dict[str, FindingDisposition] | None = None,
    refused_dispositions: list[RefusedDisposition] | None = None,
    claim_tier_enabled: bool = False,
    disposition_drift_check_enabled: bool = True,
    pre_validation_rejected: list[RejectedFinding] | None = None,
    reviewer_label: str = CODEX_REVIEWER_LABEL,
    settled_suppression: Callable[[ReviewVerdict], ReviewVerdict] | None = None,
) -> tuple[AutoDevResult, ReviewVerdict | None]:
    """Map consolidated review documents to a typed AutoDevResult.

    Disposition:
    - a role the read-only guard refused (#4249) → blocked/read_only_role_wrote,
      ``retry_eligible=False``, no verdict, whatever documents other roles wrote.
    - a role hit the codex usage limit (#4171) → blocked/codex_usage_limit,
      ``retry_eligible=True``, no verdict, whatever documents other roles wrote.
    - zero documents (all roles failed/skipped) → blocked/CODEX_REVIEW_UNPARSEABLE,
      with ``failures`` folded into ``details`` and ``retry_eligible=True`` when
      at least one failure is transient (``codex_timeout``/``budget_exhausted``/
      ``codex_model_capacity``) (MUST_FIX 2, #1236; capacity added by #1836).
    - consolidated verdict is blocking            → blocked/CODEX_MUST_FIX_FINDINGS
    - verdict carries a mechanically-rejected MUST_FIX (validation dropped it
      before adjudication) → blocked/CODEX_MUST_FIX_MECHANICALLY_REJECTED
      (#1714). Ordered AFTER the blocking check (a surviving MUST_FIX is the
      stronger, actionable signal and keeps its own reason) and BEFORE the
      partial check (a MUST_FIX thrown away unread is more specific than "the
      roster was incomplete"). ``verdict.blocking`` stays False on this path by
      design — see ``_const.CODEX_MUST_FIX_MECHANICALLY_REJECTED`` for why the
      fix loop must not be entered.
    - a reviewer run failed structurally while claiming a MUST_FIX or SHOULD_FIX
      finding → blocked/CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS (#2029).
      Ordered immediately after the mechanically-rejected branch and BEFORE the
      partial one, on that branch's own logic: a role that reported findings we
      then threw away unread is more specific than "the roster was incomplete",
      and only the former says something was actually lost. It sits BELOW the
      two MUST_FIX branches because both of those carry the finding's own text
      for an operator to act on, where this one carries only a count.
    - documents present but at least one selected role skipped/errored without
      producing one (a partial review) → blocked/CODEX_REVIEW_PARTIAL — a
      review that silently proceeded on an incomplete roster would be exactly
      the "spuriously clean sentinel" risk the ``agents_run`` gate exists to
      catch (Decision 7, #1236). ``retry_eligible`` is derived from
      ``failures`` the same way as the zero-documents branch above (#1836
      review finding): a capacity blip hitting one role while others still
      produced documents must not silently fall back to non-retry-eligible
      just because the roster wasn't a total wipeout.
    - documents complete and non-blocking, but the branch *measures* an empty
      diff against ``origin/<default_branch>`` (0 files / 0 lines) →
      ``empty_diff_blocked`` + ``empty_diff_no_commits`` (#1870). Ordered last
      among the non-clean branches because it is the only one that is not about
      the review at all: the reviewers did their job, there was simply nothing
      under them. An *unmeasurable* worktree (``compute_branch_diff_scope``
      returns ``None``) is explicitly NOT this case and still falls through.
    - documents complete and non-blocking, but no scope tier source exists (no
      ``**Scope tier:**`` marker in ``.cw/plan.md``, no ``small``/``large``
      ``scope_hint``, and an unmeasurable diff) → blocked/
      ``scope_tier_unresolvable``, ``retry_eligible=True`` with a recovery
      hint (#2767). The tier is resolved by
      :func:`~cw.plan_files.resolve_review_scope_tier` in the Claude review's
      order; defaulting to small would let a large ticket skip its approval
      gate.
    - otherwise, tier large → review_pending_approval (#2767): dispatch parks
      the row at REVIEW until the operator approves it.
    - otherwise (documents complete, no MUST_FIX, tier small) → stage_complete

    Returns ``(result, verdict)``; ``verdict`` is ``None`` only on the zero-
    documents path (nothing to render into a review comment).

    ``metrics_by_role`` (#1710) is per-role codex audit telemetry, threaded
    into :func:`consolidate_verdict` so it lands on ``verdict.agents_run``. It
    is deliberately unused on the zero-documents branch: no ``ReviewVerdict``
    is built there, so the telemetry has nowhere to attach. Nothing in the
    disposition table or :func:`_derive_health` reads it (R2).

    ``capability`` (#1709) is the probed filesystem-capability verdict the
    reviewer prompts were built against. Same shape and same non-influence as
    ``metrics_by_role``: recorded onto the ``ReviewVerdict``, never read by the
    disposition table or :func:`_derive_health`. It is optional so callers with
    no such concept (and the direct-synthesis tests) record nothing rather than
    a mode nobody probed.

    ``agent_spec_status`` (#1773) is the per-role agent-spec resolution record
    the reviewer prompts were built from. Same shape and same non-influence as
    ``capability``: recorded onto the ``ReviewVerdict`` (and from there onto
    the rendered comment), never read by the disposition table or
    :func:`_derive_health` — a reviewer that ran unspecified still produced a
    document, and its degradation is reported, not adjudicated here.

    ``review_config`` (#3038) is where the pass read the repository's review
    configuration from and which of those files the branch edited. Same shape
    and same non-influence as ``agent_spec_status``: recorded onto the
    ``ReviewVerdict`` and rendered into the comment, never read by the
    disposition table or :func:`_derive_health`.

    ``voided_findings`` (#1814) is the operator-settled REJECT record fetched
    off the ticket thread. Unlike every optional argument above it is NOT
    merely recorded: a matching re-derived finding is stamped
    ``disposition="rejected"`` and drops out of ``must_fix``/``blocking``
    before the disposition table below is consulted. It has to be applied here
    rather than at either call site because both of them — ``core.run_review``
    and the fix loop's ``_rereview`` — reach the blocking check through this
    function, and a suppression applied at only one would let the same voided
    finding re-park the run from the other.

    ``finding_dispositions`` (#1838) is the cross-round adjudication ledger,
    and is applied the same way and in the same place as ``voided_findings``
    directly above — a matching REJECTED entry is stamped
    ``disposition="rejected"`` before the disposition table is consulted. It is
    a SECOND suppression mechanism, not a replacement: a void is
    evidence-anchored and lapses when the code moves, an adjudication is
    fingerprint-keyed and does not. Applied here for the identical reason —
    both call sites reach the blocking check through this function.

    ``refused_dispositions`` (#2210 round 3) are the marker records the write
    path refused for failing provenance. They never entered
    ``finding_dispositions``, so they are forwarded to
    ``suppress_adjudicated_findings`` to be reported on the verdict beside the
    refusals it derives from the ledger itself.

    ``claim_tier_enabled`` (#2210) arms that ledger's fuzzy second matching
    tier for this pass. Default False — the fail-safe floor — so a call path
    that never threads it is off. It is forwarded, along with this function's
    own ``reviewed_sha``, straight into ``suppress_adjudicated_findings``:
    with the gate closed the tier still measures itself, recording one
    ``review.finding_claim_shadowed`` event per finding it would have
    suppressed. See ADR-0016.

    ``pre_validation_rejected`` (#2029) is the findings ``run_codex_roles``
    rescued out of their documents at parse time, threaded straight into
    :func:`consolidate_verdict`. Like ``voided_findings`` and unlike the purely
    recorded arguments above, it is NOT merely recorded: a schema-invalid
    MUST_FIX among them populates ``verdict.rejected_must_fix`` and takes the
    mechanically-rejected branch below, through #1714's existing gate.

    ``planned_files`` (#2112) is derived here, not accepted as a parameter: the
    worktree's ``.cw/plan.md`` is loaded via the same
    :func:`~cw.codex_review._context._load_ticket_context` reader
    ``_prepare_review_pass`` already uses for prompt assembly, and its
    ``## Files Modified`` manifest is parsed via
    :func:`~cw.plan_files.parse_plan_files_modified` and threaded into
    :func:`consolidate_verdict` so every accepted finding's
    ``AcceptedFinding.in_plan_scope`` is stamped instead of staying
    permanently ``None``. ``None`` when ``.cw/plan.md`` is absent — matching
    the pre-#2112 output byte-for-byte on that path.

    ``fix_loop_enabled`` (#1705) is the caller's own already-known fix-loop
    state, threaded only as far as :func:`render_verdict_comment` on the
    blocking branch — it discriminates a fix-loop-disabled single pass from a
    fix-loop-enabled pass whose cycle-0 review was already clean, a history
    ``ReviewVerdict.review`` alone cannot distinguish (R1). Like
    ``metrics_by_role``, it is unused on the zero-documents branch.

    ``reviewer_label`` (#2791) is forwarded to :func:`render_verdict_comment`
    on the same blocking branch, so the title embedded in ``blocker.details``
    names the backend that actually reviewed (``"Claude"`` for the confirm
    round). The ``"Codex"`` default keeps every existing caller unchanged.

    ``settled_suppression`` (#2791) is a third suppression seam, applied after
    the two above: the codex-lane confirm gate passes the convergence ledger's
    ``suppress_settled``, so a finding the ledger already settled is stamped
    before the blocking check and the result agrees with what the ledger
    records. ``None`` (every other caller) leaves the verdict unchanged.
    """
    no_review = _no_review_result(
        task=task,
        worktree=worktree,
        documents=documents,
        failures=failures,
        session_id=session_id,
    )
    if no_review is not None:
        return no_review, None
    plan_text, _ticket_text = _load_ticket_context(worktree)
    planned_files = (
        parse_plan_files_modified(plan_text) if plan_text is not None else None
    )
    verdict = _with_review_config(
        _with_agent_spec_status(
            _with_capability(
                consolidate_verdict(
                    documents,
                    diff,
                    reviewed_sha,
                    worktree=worktree,
                    failed_reviewers=failures,
                    metrics_by_role=metrics_by_role,
                    pre_validation_rejected=pre_validation_rejected,
                    planned_files=planned_files,
                ),
                capability,
            ),
            agent_spec_status,
        ),
        review_config,
    )
    # #1814: applied between consolidation and the disposition table, so every
    # branch below (blocking, mechanically-rejected, partial, clean) sees the
    # suppressed state. The returned adjudications are the Claude path's to
    # record; this path has no ADJUDICATIONS array and needs none — the same
    # outcome is already stamped on `verdict.accepted`.
    verdict, _voided_adjudications = apply_voided_suppression(
        verdict, voided_findings or [], ticket_id=task.ticket_id
    )
    # #1838: the second suppression seam, applied in the same window and for
    # the same reason. Ordered AFTER the void pass deliberately — it recomputes
    # must_fix from the stamped dispositions, so it composes with whatever the
    # void pass already suppressed rather than resurrecting it.
    # #2232: `worktree` is what turns drift surfacing on — a match whose file
    # moved since the record's own reviewed_sha is reported instead of applied.
    # It costs nothing to thread: this function already takes the worktree the
    # pass reviewed, which is the only repo the two shas are resolvable in.
    verdict = suppress_adjudicated_findings(
        verdict,
        finding_dispositions or {},
        ticket_id=task.ticket_id,
        claim_tier_enabled=claim_tier_enabled,
        reviewed_sha=reviewed_sha,
        refused=refused_dispositions,
        worktree=worktree,
        disposition_drift_check_enabled=disposition_drift_check_enabled,
    )
    if settled_suppression is not None:
        verdict = settled_suppression(verdict)
    # #2984/#3793: after every suppression seam, so a finding the operator
    # already settled (stamped `rejected` above) is never re-stamped as a hold.
    verdict = stamp_held_findings(verdict)
    block_reason = _verdict_block_reason(verdict)
    if block_reason is not None:
        blocked = make_codex_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=block_reason,
            details=render_verdict_comment(
                verdict,
                fix_loop_enabled=fix_loop_enabled,
                reviewer_label=reviewer_label,
            ),
        )
        return blocked.model_copy(update={"review": verdict.review}), verdict
    if failures:
        partial = make_codex_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=CODEX_REVIEW_PARTIAL,
            details=_format_failures_detail(failures, session_id=session_id),
            retry_eligible=_has_transient_failure(failures) or None,
        )
        return partial.model_copy(update={"review": verdict.review}), verdict
    branch = git_output(["rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree).strip()
    # Why: files/lines_actual were hardcoded 0/0 — a code-level placeholder that
    # reported "this review covered nothing" for every clean pass (#1487). Measure
    # them instead. compute_branch_diff_scope is called directly rather than
    # reconcile_result_scope because there is no self-report here to reconcile
    # against, so the mismatch-warning layer would fire on every clean review.
    # None (unverifiable git state) keeps today's 0/0 behavior.
    measured = compute_branch_diff_scope(worktree, default_branch)
    if measured is None:
        _log.warning(
            "scope_verification_unavailable: ticket=%s worktree=%s could not be "
            "measured against origin/%s; reporting files=0 lines_actual=0",
            task.ticket_id,
            worktree,
            default_branch,
        )
    # #1870: a *measured* 0/0 is not a clean pass -- there is no diff to have
    # reviewed and nothing for FINALIZE to open a PR over. Deliberately keyed on
    # the measurement already taken above rather than a second
    # `commits_ahead_of_default` subprocess: same practical classification, no
    # new git call on the common (non-empty) path. The `measured is not None`
    # guard is load-bearing -- an *unmeasurable* worktree also reports 0/0 into
    # the scope block below, and conflating the two would park every clean
    # review whose git state could not be read (the warning above is exactly
    # that case). Since #2767 an unmeasurable worktree completes only when the
    # plan marker or scope_hint supplies a tier; with neither it blocks as
    # scope_tier_unresolvable below, never as an empty diff.
    if (
        measured is not None
        and measured["files"] == 0
        and measured["lines_actual"] == 0
    ):
        empty = _empty_diff_result(
            task=task,
            worktree=worktree,
            branch=branch,
            default_branch=default_branch,
            verdict=verdict,
        )
        return empty, verdict
    # #2767: the Claude review's tier order (plan marker, scope_hint, measured
    # diff), exhausted before blocking. Never a silent small: a large tier
    # parks at REVIEW for the operator's approval instead of advancing.
    tier = resolve_review_scope_tier(
        plan_text,
        task.scope_hint,
        (measured["files"], measured["lines_actual"]) if measured else None,
    )
    if tier is None:
        unresolvable = _tier_unresolvable_result(
            task=task,
            worktree=worktree,
            plan_text=plan_text,
            default_branch=default_branch,
            verdict=verdict,
        )
        return unresolvable, verdict
    result = AutoDevResult(
        schema_version=BLOCKED_RESULT_SCHEMA_VERSION,
        ticket_id=task.ticket_id,
        status=(
            "review_pending_approval" if tier == SCOPE_TIER_LARGE else "stage_complete"
        ),
        stage_reached=STAGE3_REVIEW,
        scope=Scope(
            tier=tier,
            files=measured["files"] if measured is not None else 0,
            # lines_estimate stays 0: a plan/scope_hint line-count mapping is a
            # follow-on, same as synthesize_git_result's own precedent.
            lines_estimate=0,
            lines_actual=measured["lines_actual"] if measured is not None else 0,
            forbidden_touched=False,
        ),
        plan_source="none",
        branch=branch,
        fork_point_sha=None,
        commits=[],
        review=verdict.review,
        health=_derive_health(documents),
        friction_highlights=_format_degraded_document_highlights(
            documents, session_id=session_id
        ),
        worktree_path=str(worktree),
    )
    return result, verdict
