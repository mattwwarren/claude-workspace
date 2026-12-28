"""Status/stage/scope vocabulary for the ``<<<AUTO_DEV_RESULT`` sentinel.

The closed-enum ``Literal`` aliases (:data:`SchemaVersion`, :data:`Status`,
:data:`StageReached`, :data:`ScopeTier`, :data:`PlanSource`,
:data:`RealCommitOutcome`), the derived
frozensets that classify them, the blocker-reason registry, and the two
classifier functions that read it. Depends on nothing else in this package —
the root of the ``_vocab -> _validators -> _models -> _result`` layering.

Spec: ``docs/headless-contract.md`` (§4 enum, §8 versioning). Package split:
issue #2193.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from cw.models import DispatchSkipReason, QueueItemStatus
from cw.stage_preflight import PreflightReason, canonical_reason

# Pinned logger name for every record the schema package emits. Deliberately a
# literal, not ``__name__``: the pre-split ``schema.py`` logged under this fixed
# name, and anything filtering/configuring logging by exact logger name must keep
# seeing it after the package split (#2193).
_LOGGER_NAME = "cw.auto_dev_result"

# Best-effort wire key used by both the sentinel validator and parse-boundary
# premise coercion for issue #2432. Keep the spelling in one place.
IMPACT_REASON_KEY = "impact_reason"

# Accepted sentinel schema versions. Single source of truth: parse.py derives
# SUPPORTED_SCHEMA_VERSIONS (its pre-Pydantic gate) from this Literal via
# get_args, so a version bump edits exactly one place (#1535 drift class).
SchemaVersion = Literal[1, 2, 3, 4, 5, 6, 7, 8, 9]

# v9 (#1745): the fix loop's real-commit outcome on `Review.had_real_commit`.
# A named tri-state rather than `bool | None`, so no consumer can read the
# unknown case as "no commit" through truthiness.
RealCommitOutcome = Literal[
    # At least one fix cycle produced a real commit (OR'd across cycles).
    "committed",
    # The fix loop ran but every cycle's fix invocation was a no-op.
    "no_op",
    # Not reported: no fix loop finalized this review, or a legacy payload
    # predates the field.
    "unknown",
]


class OperatorConstraintsSource(StrEnum):
    """Where a codex fix loop's operator constraints came from (#3055, RFC 0018 S3).

    Stamped on ``Review.operator_constraints_source`` when the codex fix loop
    engaged and the exit built a finalized review. ``TRACKER_UNREADABLE``
    means the tracker is not GitHub (or unset), so operator comments could
    not be read, and the row carried no constraint entries either. Additive,
    no ``schema_version`` bump; ``None`` on the model means the producer did
    not report it.
    """

    COMMENT = "comment"
    ROW = "row"
    COMMENT_AND_ROW = "comment_and_row"
    NONE = "none"
    TRACKER_UNREADABLE = "tracker_unreadable"


Status = Literal[
    "shipped",
    # RFC 0005 B2 intermediate stage-success status (#699). PR-less: IMPL
    # pushes a branch but does not create a PR (FINALIZE does). Accepted under
    # all supported schema versions (same rollout exception as _V4_STATUSES)
    # until the auto-dev-impl producer skill bumps its emitted schema_version.
    "stage_complete",
    "plan_pending_approval",
    "review_pending_approval",
    "merge_gate_blocked",
    # PR created but awaiting CI / merge gate (#899). Non-null pr required;
    # parse boundary coerces status=blocked+non-null pr to this status.
    "merge_pending",
    "scope_exceeded",
    "forbidden_area",
    "blocked",
    "no_op",
    "ambiguities_pending_resolution",
    "premises_pending_verification",
    # #1870: the branch has zero commits ahead of origin/<default_branch> at
    # IMPL/REVIEW exit, or as measured by the dispatch-level empty-diff gate --
    # never a clean pass. Post-branch (unlike scope_exceeded/forbidden_area), so
    # it carries a non-null branch and may carry a blocker. Accepted under all
    # supported schema versions (same rollout exception as _V4_STATUSES) until
    # the producer skills bump their emitted schema_version to 6.
    "empty_diff_blocked",
    # #1862: this ticket already has an open, unmerged PR from an earlier
    # dispatch, so the run refuses rather than re-implementing on top of work
    # already in review. Distinct from no_op (nothing is complete -- the PR is
    # unmerged) and from blocked (nothing is broken -- the PR is healthy, just
    # not this session's to duplicate). May be reported pre-branch (the Stage 0
    # intake self-check) or post-branch (discovered mid-IMPL on a resume), so
    # it is NOT a _PRE_BRANCH_STATUSES member and may carry a blocker naming
    # the discovered PR. Accepted under all supported schema versions (same
    # rollout exception as _V4_STATUSES) until the producer skills bump their
    # emitted schema_version to 7.
    "stale_dispatch",
]
# Statuses introduced after v1. Emitting one under schema_version=1 is a
# producer bug — it would silently degrade for downstream tools that key off
# the version field.
_V2_STATUSES: frozenset[str] = frozenset({"no_op"})
# Lowest schema_version that may legally carry a v2-introduced status.
_MIN_V2_SCHEMA_VERSION = 2
# Statuses introduced in v4 (issue #191). Per rollout exception (issue #316),
# accepted under all supported schema versions (v2, v3, v4) until the producer
# skill bumps its emitted schema_version to v4.
_V4_STATUSES: frozenset[str] = frozenset(
    {"ambiguities_pending_resolution", "premises_pending_verification"}
)
# Named status sets for the B2 stage-advance decision table (RFC 0005 B2).
# Placement: next to PAUSED_FOR_USER_INPUT_STATUSES per R9.
SCOPE_GATED_APPROVAL_STATUSES: frozenset[str] = frozenset(
    {"plan_pending_approval", "review_pending_approval"}
)
# Public alias for consumers that need to check whether a status indicates the
# session is paused waiting for human input (issue #129). Includes the v4
# ambiguity/premises statuses plus the approval-pending states (#633).
# DRY: SCOPE_GATED_APPROVAL_STATUSES is composed in here (RFC 0005 B2).
PAUSED_FOR_USER_INPUT_STATUSES: frozenset[str] = (
    _V4_STATUSES | SCOPE_GATED_APPROVAL_STATUSES
)
STAGE_SUCCESS_STATUSES: frozenset[str] = frozenset({"shipped", "stage_complete"})
# The empty-diff park status. Named because cw's codex producers (the IMPL
# gate and result, the REVIEW synthesis, the stage-facts stamper) share it
# (#3537); the Status Literal keeps its own spelling (a type position).
EMPTY_DIFF_STATUS: Literal["empty_diff_blocked"] = "empty_diff_blocked"
STAGE_FAILURE_STATUSES: frozenset[str] = frozenset(
    {
        "blocked",
        "merge_gate_blocked",
        "scope_exceeded",
        "forbidden_area",
        EMPTY_DIFF_STATUS,
        "stale_dispatch",
    }
)
# blocker.reason (open enum, §4.2) paired with the empty_diff_blocked status
# above. Named rather than inlined because two producers write it -- the
# codex-review synthesis path and the auto-dev-review producer skill -- and a
# typo in either would be invisible to the closed-enum status check. See #1870.
EMPTY_DIFF_BLOCKER_REASON: Literal["empty_diff_no_commits"] = "empty_diff_no_commits"
# Clean-mode convergence blockers (#2787). Keep the wire identifiers named so
# validators, routing sets and renderers cannot drift apart.
REVIEW_NOT_CONVERGING_BLOCKER_REASON: Literal["review_not_converging"] = (
    "review_not_converging"
)
CONFIRM_BACKEND_UNAVAILABLE_BLOCKER_REASON: Literal["confirm_backend_unavailable"] = (
    "confirm_backend_unavailable"
)
# GitHub #2321 — a worker dependency park: the upstream PR must merge first.
# Optionally carries ``Blocker.depends_on_pr`` (same-repo PR number) or, since
# #3634, ``Blocker.depends_on_pr_ref`` (``"owner/repo#N"``, armed only for the
# holder's own repo); with one, routing stamps a ``dependency_hold`` row that
# frees its lane slot. Additive on the sentinel: no ``schema_version`` bump.
DEPENDENCY_UNMERGED_BLOCKER_REASON: Literal["dependency_unmerged"] = (
    "dependency_unmerged"
)
# blocker.reason (open enum, §4.2) paired with the stale_dispatch status above.
# Named for the same reason EMPTY_DIFF_BLOCKER_REASON is: two producers write
# it (the auto-dev-intake Stage 0 self-check and the auto-dev-plan Stage 1
# resume-path check), and a typo in either would be invisible to the
# closed-enum status check. Deliberately distinct from
# cw.dev_queue.dispositions._PRE_DISPATCH_STALE_PR_REASON, which names the
# *code-side* gate's park -- that one is never emitted by an agent. See #1862.
STALE_DISPATCH_BLOCKER_REASON: Literal["pr_already_open"] = "pr_already_open"
# Public blocker reasons used by the opencode tracker-operation prompt. Keep
# these identifiers named so prompt text and diagnostics cannot drift apart.
PLAN_MISSING_CONTEXT_BLOCKER_REASON: Literal["plan_missing_context"] = (
    "plan_missing_context"
)
TRACKER_TOOL_UNAVAILABLE_BLOCKER_REASON: Literal["tracker_tool_unavailable"] = (
    "tracker_tool_unavailable"
)
# A claude-native stage's `cw ticket snapshot --json` run failed, so no ticket
# comment may grant anything (#4599).
TICKET_HELPER_FAILED_BLOCKER_REASON: Literal["ticket_helper_failed"] = (
    "ticket_helper_failed"
)
# The two plan review stations' block reasons: auto-dev-plan emits them, and
# the codex PLAN executor's binding stations park with them (#3499).
PLAN_UNREVIEWABLE_BLOCKER_REASON: Literal["plan_unreviewable"] = "plan_unreviewable"
PLAN_UNSOUND_BLOCKER_REASON: Literal["plan_unsound"] = "plan_unsound"
# The codex PLAN review rounds' two hard exits (RFC 0024 P3, #4254): the
# revision cap reached with blocking findings still open, and a deadlock (a
# section unchanged across two post-revision reviews, or a dispute held twice).
PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON: Literal["plan_review_unconverged"] = (
    "plan_review_unconverged"
)
PLAN_REVIEW_DEADLOCK_BLOCKER_REASON: Literal["plan_review_deadlock"] = (
    "plan_review_deadlock"
)
# The generic agent-side block: producer skills emit it, and the codex lanes
# emit it for engine-round, unresolvable-engine and finalize failures. Named so
# those producers share one spelling (#3438).
AGENT_BLOCK_BLOCKER_REASON: Literal["agent_block"] = "agent_block"
# The codex PLAN resume round's two hard exits (#3464): the round cap reached
# with items still open, and a DEFERRED premise stub left unresolved.
AMBIGUITY_SCAN_UNCONVERGED_BLOCKER_REASON: Literal["ambiguity_scan_unconverged"] = (
    "ambiguity_scan_unconverged"
)
DEFERRED_STUB_UNRESOLVED_BLOCKER_REASON: Literal["deferred_stub_unresolved"] = (
    "deferred_stub_unresolved"
)
# Blocker reasons at Stage.FINALIZE eligible for automatic regress to IMPL.
# "agent_block" covers prep-pr gate failures (diff-cover, etc.) that a fresh
# impl session can fix by adding missing tests. Reasons absent here (e.g.
# "no_result_emitted") stay BLOCKED_ON_USER. Open enum per §4.2 — add reasons
# as the producer skill evolves. See GitHub #770.
FINALIZE_REGRESS_BLOCKER_REASONS: frozenset[str] = frozenset(
    {AGENT_BLOCK_BLOCKER_REASON}
)
# Blocker reasons that mean "we can't reach the operator/a dependency right
# now", not "this leg is broken" (RFC 0011 A1). Distinct axis from
# FINALIZE_REGRESS_BLOCKER_REASONS above -- self-heals nothing, just tags the
# park so the attention layer and (later, A4) auto-resume can tell it apart
# from a genuine `blocked`. push_auth_failed (#1049) is retro-classified as
# the first instance. dependency_unmerged (#2260) is the second: a ticket
# split into a dependency chain (the #2233/#2213 precedent) whose downstream
# leg can't proceed until the upstream PR merges -- an unreachable dependency,
# not a broken leg. impl_comments_unreadable_after_regress (#2415) is the
# third: Orientation's live tracker-comment fetch failed on an IMPL entry
# reached via `_stage_regress`, so the operator/tracker is unreachable right
# now, not that the implementation itself is broken.
IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON: Literal[
    "impl_comments_unreadable_after_regress"
] = "impl_comments_unreadable_after_regress"
OPERATOR_UNAVAILABLE_BLOCKER_REASONS: frozenset[str] = frozenset(
    {
        "push_auth_failed",
        "operator_unavailable",
        DEPENDENCY_UNMERGED_BLOCKER_REASON,
        IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
        # #2787: converge-to-clean confirm round could not run (backend
        # unavailable) -- an operator-recoverable park, not a broken leg.
        CONFIRM_BACKEND_UNAVAILABLE_BLOCKER_REASON,
    }
)
# blocker.reason emitted when a stage finds a destructive directive (delete a
# remote branch, force-push/rewrite shared history, discard work, close or
# reopen a ticket) sourced from a tracker comment rather than from the
# operator directly. Named here because both the producer skills and this
# registry reference it; see .claude/commands/auto-dev.md's "Comment
# provenance rule" for the gate itself (#2097).
DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON: Literal[
    "destructive_directive_requires_operator"
] = "destructive_directive_requires_operator"
# blocker.reason emitted at FINALIZE when the diagnosed root cause of a gate
# failure is state on origin/main (or another external dependency) that
# predates this branch's own changes -- a corrupted released CHANGELOG
# section, a required external PR, an infrastructure gate -- so a fresh
# IMPL session has nothing on the branch to fix. Distinct from
# OPERATOR_UNAVAILABLE_BLOCKER_REASONS (RFC 0011 A1): that axis means "we
# can't reach the operator/a dependency right now", self-healing nothing but
# the reachability; this means the block is real and needs the orchestrator to
# actually act (fix main, land the dependency), not just become reachable.
# Deliberately absent from FINALIZE_REGRESS_BLOCKER_REASONS -- see that
# constant's docstring. See GitHub #2320.
EXTERNAL_STATE_BLOCKER_REASON: Literal["external_state_block"] = "external_state_block"
# blocker.reason emitted by Step 2.5 gate 2 (check_plan_scope_conformance.py)
# when the delivered diff outgrew the plan's file enumeration (#1779). Named so
# `cw dev-queue approve --scope-drift` can gate on it: that path applies only
# to a row parked with exactly this blocked_reason (#2337).
PLAN_SCOPE_DRIFT_BLOCKER_REASON: Literal["plan_scope_drift"] = "plan_scope_drift"
# blocker.reason a review lane emits when the client configures a repo review
# engine its backend cannot run (#3216, RFC 0018 A4): opencode and local refuse
# in the dispatch pre-flight (cause=backend_unsupported); the codex lane
# refuses at the start of the background run when the default-branch skill has
# an invalid cw-engine.json or one that does not declare codex
# (cause=manifest_invalid or codex_not_declared; no_codex_manifest is no longer
# emitted since #4332, a skill with no manifest runs one codex turn, though
# older parked rows carry it). Never retryable: the operator fixes the config or
# the manifest, then requeues.
# Compatibility export: the canonical value lives in the neutral stage
# pre-flight vocabulary so producers and readers share one definition.
REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON: Literal[
    "review_engine_unsupported_backend"
] = PreflightReason.REVIEW_ENGINE_UNSUPPORTED_BACKEND.value
# blocker.reason headless finalize emits when a gate call was cut off at the
# foreground ceiling, in Step 4c.6 on the reuse path (#3372). The row
# parks BLOCKED_ON_USER at FINALIZE for the orchestrator to run the gate by
# hand. Deliberately absent from FINALIZE_REGRESS_BLOCKER_REASONS (a fresh
# IMPL session cannot make a slow gate faster) and from
# OPERATOR_UNAVAILABLE_BLOCKER_REASONS (the gate did not finish; nothing is
# merely unreachable). Finalize's Create-path gate-timeout classifier (#3380)
# also emits it, at `stage4b_pr_create` with no `pr_info`, when a cut-off
# `/prep-pr` Step 7 gate or Step 8 ship-it pre-PR gate is what stopped the run
# before a PR existed, no gate failed and the worktree is clean, however the
# stop was reported (#4049). Otherwise the run keeps its `agent_block`. Finalize
# Step 4c.1b (#4064) emits the same create-path form when its own pre-spawn gate
# run is cut off. No longer produced; kept for stored rows: gate calls now run
# as gate jobs, which have no time limit, and park GATE_NOT_RUN_BLOCKER_REASON.
GATE_TIMEOUT_BLOCKER_REASON: Literal["gate_timeout"] = "gate_timeout"
# blocker.reason an impl, review, PR or finalize site emits when a gate job was
# not run: the job was lost three times, or its calls errored three times in a
# row, or (on a host without the job runner) a gate call was cut off before it
# returned. Nothing passed or failed. Routed like GATE_TIMEOUT_BLOCKER_REASON:
# the row parks BLOCKED_ON_USER at the stage it was in with no regress and no
# retry charge, and a reuse-path park carries its PR. Absent from
# FINALIZE_REGRESS_BLOCKER_REASONS and from OPERATOR_UNAVAILABLE_BLOCKER_REASONS.
GATE_NOT_RUN_BLOCKER_REASON: Literal["gate_not_run"] = "gate_not_run"
# blocker.reason headless finalize emits when the base branch's
# `quality_gates.ci_evidence` maps a gate to CI checks that have not all
# finished green at the PR head (#3618): the create path deferred the gate to
# CI, or the reuse pass found a mapped check pending, missing or red, or the
# base branch declares `ci_evidence` but PyYAML is unavailable. The PR exists
# (carried in `pr_info`) and cw did not arm auto-merge; the row parks
# BLOCKED_ON_USER at FINALIZE and `cw dev-queue requeue` releases it. Absent
# from FINALIZE_REGRESS_BLOCKER_REASONS (waiting on CI is not an impl defect;
# a red mapped check takes the operator's parked-row `--regress` route) and
# from OPERATOR_UNAVAILABLE_BLOCKER_REASONS.
AWAITING_CI_EVIDENCE_BLOCKER_REASON: Literal["awaiting_ci_evidence"] = (
    "awaiting_ci_evidence"
)
# blocker.reason the Claude-native review stage emits when the independent
# confirm round after a repo review engine pass raises a new MUST_FIX or a
# never-deferrable SHOULD_FIX (#3042, RFC 0017 I3). The ledger stops with
# `confirm_must_fix`; `cw dev-queue approve --override-must-fix` releases it.
REVIEW_CONFIRM_MUST_FIX_BLOCKER_REASON: Literal["review_confirm_must_fix"] = (
    "review_confirm_must_fix"
)
# blocker.reason of a REVIEW park that holds a finding for the operator: a
# decision contest, an operator-action checklist or an evidence gap (#3862).
# The one definition; the codex park and synthesis import it from here.
REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON: Literal["review_operator_actionable"] = (
    "review_operator_actionable"
)
# blocker.reason of a codex review that ended with MUST_FIX findings. The ONE
# definition of this literal: it lives in this low-level vocabulary so queue
# readers do not import ``cw.codex_review`` (whose review context imports
# ``cw.ticket_snapshot``, which imports ``cw.dev_queue``; RFC 0019 T2, #3712).
# ``cw.codex_review`` and ``cw.stage_verification.finalize_result`` import it
# from here; nothing re-assigns it or restates the literal.
CODEX_MUST_FIX_FINDINGS: Literal["codex_must_fix_findings"] = "codex_must_fix_findings"
# Prefix reserving the explicit freeform half of the open enum (#2097). A
# reason starting with it is *declared* experimental/producer-local, so it is
# never warned about even though it is absent from KNOWN_BLOCKER_REASONS.
FREEFORM_BLOCKER_REASON_PREFIX: Literal["x_"] = "x_"
# Every blocker.reason cw or a producer skill is known to emit today (#2097).
# ADVISORY, NOT A GATE: blocker.reason stays an open enum per
# docs/headless-contract.md §4.2 -- an unrecognized reason parses and is
# surfaced verbatim, it just logs a warning and is flagged in the operator's
# view, so an *invented* reason that looks like a documented routing code
# (the #2097 incident) is visible instead of silently authoritative.
# Grouped by source; each group's owning module/doc is the place to add to.
KNOWN_BLOCKER_REASONS: frozenset[str] = (
    # .claude/commands/auto-dev.md's `blocker.reason` Values table. The
    # doc-conformance test in tests/test_agent_comment_provenance.py parses
    # that table and asserts every row appears here, so the two cannot drift.
    frozenset(
        {
            "impl_not_pushed",
            "impl_failed",
            "review_blocked",
            REVIEW_NOT_CONVERGING_BLOCKER_REASON,
            "plan_deviation",
            REVIEW_OPERATOR_ACTIONABLE_BLOCKER_REASON,
            PLAN_SCOPE_DRIFT_BLOCKER_REASON,
            REVIEW_CONFIRM_MUST_FIX_BLOCKER_REASON,
            GATE_TIMEOUT_BLOCKER_REASON,
            GATE_NOT_RUN_BLOCKER_REASON,
            AWAITING_CI_EVIDENCE_BLOCKER_REASON,
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            PLAN_UNSOUND_BLOCKER_REASON,
            PLAN_REVIEW_UNCONVERGED_BLOCKER_REASON,
            PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
            "ambiguity_scan_unconverged",
            "deferred_stub_unresolved",
            "scope_tier_stale",
            "fix_loop_pending_dispatch",
            AGENT_BLOCK_BLOCKER_REASON,
            "tool_denied",
            DESTRUCTIVE_DIRECTIVE_BLOCKER_REASON,
            EXTERNAL_STATE_BLOCKER_REASON,
            # #3041: deferrals still unticketed after finalize's one re-file,
            # or an MCP ID report that failed verification.
            "review_debt_unfiled",
        }
    )
    # Documented outside that table: docs/headless-contract.md §4.2, the
    # stage skills' own exit clauses, and the local/opencode runner prompts.
    | frozenset(
        {
            "automerge_not_armed",
            "clean_review_unsupported_backend",
            # RFC 0019 H2 (#3709): the one stage pre-flight park. Its pre-H2
            # names (finalize_unsupported_backend, codex_review_only,
            # opencode_<stage>_not_implemented) are known through
            # canonical_reason in is_known_blocker_reason.
            PreflightReason.STAGE_UNSUPPORTED.value,
            # RFC 0019 H2b (#3744): the tick-side binding reachability parks
            # and their dispatch.tick skip reason. Dispositions and skip
            # reasons, not emitted blocker.reason values; registered so their
            # legacy names (tracker_mcp_gate, tracker_mcp_gate_blocked) are
            # known through canonical_reason in is_known_blocker_reason.
            PreflightReason.BINDING_UNBOUND.value,
            PreflightReason.BINDING_UNREACHABLE.value,
            PreflightReason.BINDING_TOOL_MISSING.value,
            DispatchSkipReason.BINDING_BLOCKED.value,
            "local_main_diverged_from_origin",
            "plan_ambiguous",
            "plan_missing",
            PLAN_MISSING_CONTEXT_BLOCKER_REASON,
            "prior_pipeline_pr_open",
            "repair_entry_unsupported_backend",
            # RFC 0020 A1 (#3781): a row with a non-null base_branch on a
            # harness that does not deliver it (stage pre-flight, before spawn).
            "base_unsupported_backend",
            REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON,
            # #3055 (RFC 0018 S3): an opencode PLAN/IMPL tracker write that
            # had no tool or failed (retry_eligible: false); a failed read
            # stays plan_missing_context.
            TRACKER_TOOL_UNAVAILABLE_BLOCKER_REASON,
            TICKET_HELPER_FAILED_BLOCKER_REASON,
        }
    )
    # cw-side synthetic reasons. The literals are owned by
    # cw.auto_dev_result.parse (BLOCKER_REASON_*), cw.codex_review._const, and
    # cw.dev_queue.dispositions -- restated rather than imported because parse
    # and dispositions both import THIS module, so importing back would cycle.
    # tests/test_auto_dev_result.py pins the parse-side copies in lockstep.
    | frozenset(
        {
            "budget_exhausted",
            "codex_error",
            "codex_timeout",
            "codex_model_capacity",
            "codex_input_too_large",
            "codex_unpushed_at_exit",
            "codex_reviewer_failure_discarded_findings",
            "codex_convergence_ledger_error",
            "codex_fix_constraint_violation",
            "codex_fix_dirty_start",
            "codex_fix_gate_failed",
            "codex_fix_growth_budget_exceeded",
            "codex_fix_hook_failed",
            "codex_fix_reverted_branch",
            "codex_fix_scope_drift",
            "codex_fix_scope_violation",
            CODEX_MUST_FIX_FINDINGS,
            "codex_must_fix_mechanically_rejected",
            # #3060 (RFC 0018 C1): the codex PLAN executor's own gate set B;
            # owned by cw.stage_verification.plan_gates.
            "codex_plan_artifact_missing",
            "codex_plan_gate_failed",
            "codex_review_partial",
            "codex_review_unparseable",
            "codex_review_worktree_mutated",
            # #4171: a codex turn hit the account usage limit; owned by
            # cw.codex_review._const (lockstep-pinned in
            # tests/test_auto_dev_result.py).
            "codex_usage_limit",
            "fix_loop_diverging",
            "multiple_result_blocks",
            "no_result_emitted",
            "pr_already_open_pre_dispatch",
            # #4249 (RFC 0024 S1): a read-only role wrote during its turn;
            # owned by cw.read_only_guard (lockstep-pinned in
            # tests/test_auto_dev_result.py).
            "read_only_role_wrote",
            # #3062 (RFC 0018 C3): the codex FINALIZE executor's own reasons;
            # owned by cw.stage_verification.finalize_result (lockstep-pinned in
            # tests/test_auto_dev_result.py).
            "pr_already_terminal",
            "merge_conflict_post_push",
            "scope_tier_unresolvable",
            "schema_version_unsupported",
            "status_unknown",
            "tracker_mcp_unavailable_pre_dispatch",
            "validation_failed",
        }
    )
    # Constants defined above in this module.
    | frozenset({EMPTY_DIFF_BLOCKER_REASON, STALE_DISPATCH_BLOCKER_REASON})
    | FINALIZE_REGRESS_BLOCKER_REASONS
    | OPERATOR_UNAVAILABLE_BLOCKER_REASONS
)
# Max automatic FINALIZE→IMPL regressions per ticket; prevents ping-pong.
FINALIZE_REGRESS_CAP: int = 2
SCOPE_TIER_SMALL: Literal["small"] = "small"
SCOPE_TIER_LARGE: Literal["large"] = "large"
# Unresolved-provenance sentinel for PlanSource, e.g. when no stage has yet
# classified how a ticket's plan originated.
PLAN_SOURCE_NONE: Literal["none"] = "none"

# AutoDevResult statuses that represent terminal outcomes the dev-queue should
# never auto-retry. A phantom or stalled session that emitted one of these
# before crashing must be salvaged (dispositioned by the sentinel) rather than
# mislabeled crashed/timed-out and re-dispatched.
#
# This is the single source of truth; both reconcile.py and cli.py import it
# so the two cannot drift apart. See GitHub issues #372 and #431.
SALVAGE_TERMINAL_STATUSES: frozenset[str] = (
    frozenset(
        {
            "shipped",
            "no_op",
            "plan_pending_approval",
            "review_pending_approval",
            "merge_gate_blocked",
            # PR created, awaiting CI/merge — do not re-dispatch (#899).
            "merge_pending",
            "scope_exceeded",
            "forbidden_area",
            # #1870. Explicit member: this set is hand-maintained and does NOT
            # derive from STAGE_FAILURE_STATUSES, so a crashed worker whose last
            # sentinel reported an empty diff would otherwise be mislabeled
            # crashed and re-dispatched onto the same empty branch.
            "empty_diff_blocked",
            # #1862. Explicit member for the same reason: a crashed worker
            # whose last sentinel reported an already-open PR would otherwise
            # be re-dispatched onto the exact ticket the sentinel just refused.
            "stale_dispatch",
        }
    )
    | PAUSED_FOR_USER_INPUT_STATUSES
)

# Stage-advance success statuses that are NOT terminal salvage targets — i.e.
# they must advance the pipeline to the next stage rather than be dispositioned
# as a terminal outcome. Today this is exactly {stage_complete}: the PR-less
# intermediate stage-success status (#699). "shipped" is excluded because it is
# in SALVAGE_TERMINAL_STATUSES (terminal-salvage already handles it). Used by the
# reconcile phantom path to route an exited worker's emitted advance sentinel
# through apply_staged_decision instead of reverting it as a crash (#716).
INTERMEDIATE_ADVANCE_STATUSES: frozenset[str] = (
    STAGE_SUCCESS_STATUSES - SALVAGE_TERMINAL_STATUSES
)

# Salvage-routing hold set (#1566): every status whose live dispatch
# Rule 1/2/5/3b routes to BLOCKED_ON_USER rather than completing the task.
# SCOPE_GATED_APPROVAL_STATUSES is not its own term here -- it is already a
# subset of PAUSED_FOR_USER_INPUT_STATUSES (see test_paused_is_superset_of_
# scope_gated). Composed from the SAME frozensets dispatch/routing.py's Rule
# 1/2/5 membership tests read, and the "merge_pending" literal Rule 3b
# matches, so a status added to one side cannot silently drift the other.
SALVAGE_HOLD_STATUSES: frozenset[str] = (
    STAGE_FAILURE_STATUSES
    | PAUSED_FOR_USER_INPUT_STATUSES
    | frozenset({"merge_pending"})
)


def is_known_blocker_reason(reason: str) -> bool:
    """Return True if *reason* is registered or declared freeform (#2097).

    Single source of truth for the "should this reason be flagged to the
    operator" question: the :class:`Blocker` warn-only validator, dispatch
    routing's ``SESSION_NEEDS_ATTENTION`` breadcrumb, and
    ``cw dev-queue tasks``' REASON column all read it, so the ``x_`` freeform
    carve-out cannot be honored at one site and missed at another.

    Never a gate — ``blocker.reason`` remains an open enum (§4.2). A False
    answer means "surface it as unrecognized," never "reject it." A pre-H2
    stage reason is read through :func:`cw.stage_preflight.canonical_reason`,
    so a row parked before RFC 0019 H2 (#3709) is still known.
    """
    return canonical_reason(reason) in KNOWN_BLOCKER_REASONS or reason.startswith(
        FREEFORM_BLOCKER_REASON_PREFIX
    )


def queue_status_for_terminal_sentinel(status: Status) -> QueueItemStatus:
    """Classify a terminal sentinel status as a hold or a completion.

    Single source of truth for "does this status need the orchestrator's
    triage before the ticket can move again," consumed by the reconcile salvage path
    (``cw.reconcile._shared._queue_status_for_salvaged``) so a worker that
    dies mid-sentinel is dispositioned the same way a live observer would
    have routed it (#1566). Live dispatch's Rule 1/2/5/3b
    (``cw.dispatch.routing._route_staged_decision``) does not call this
    function -- it has its own independent branch that reads the same
    underlying frozensets. The two are kept in sync by
    ``test_salvage_dispatch_hold_membership_is_single_source_of_truth``, not
    by a shared call site.

    Deliberately narrower than dispatch's routing table -- it answers only
    "is this a hold," not how to get there. It does NOT reproduce Rule 3 /
    ``_route_stage_success``'s stage-advance semantics or its
    ``_park_finalize_hold`` / ``_park_signoff_gate`` branches (salvage has no
    live task to advance -- the worker is dead), nor Rule 5a's FINALIZE-regress
    branch (salvage never regresses). Disposition computation
    (``_hold_aware_disposition``) and event emission stay dispatch/salvage-
    caller concerns.
    """
    if status in SALVAGE_HOLD_STATUSES:
        return QueueItemStatus.BLOCKED_ON_USER
    return QueueItemStatus.COMPLETED


# NOTE: stage1_pre_flight (StageReached) and "none" (PlanSource) are NOT
# gated by schema_version. Spec §8 says enum additions require a version
# bump (v3), and v3 IS the official home for these values, BUT the producer
# skill emits them under v2 today (see #103). One-time rollout exception:
# accept under v2 AND v3 until the skill bumps. When skill emits v3, this
# exception can be removed and a `_V3_STAGES`/`_V3_PLAN_SOURCES` gate added.
#
# Also accepted ungated: "github_issue_existing" (PlanSource). The producer
# emits this for GitHub-sourced runs (the post-Linear analog of
# "linear_existing"); the parser previously rejected every such run as
# validation_failed (see #190). Treated identically to "linear_existing" —
# pure producer-side relabeling, no consumer behavior change. Accepted under
# v2 and v3 (the producer emits at v2 today per captured payloads).
StageReached = Literal[
    "stage1_pre_flight",
    "stage1_plan",
    "stage2_impl",
    "stage3_review",
    "stage4a_merge_gate",
    "stage4b_pr_create",
    "stage5_post_create",
]
# Runtime counterpart for producers and validators that need the canonical
# Stage 3 wire identifier without repeating the literal (#2787).
STAGE3_REVIEW: Literal["stage3_review"] = "stage3_review"
# Short-form stage codes emitted by the auto-dev producer's resume-detection
# substates (e.g. ``s5_ci_pending`` instead of ``stage5_post_create``).
# ``AutoDevResult._normalize_stage_reached`` maps these to their nearest
# full-form canonical equivalent before Pydantic validates the Literal.
# Unknown values pass through unchanged and fail the Literal check loudly.
# See issue #292 for the root-cause analysis.
_STAGE_REACHED_ALIASES: dict[str, str] = {
    "pre_flight": "stage1_pre_flight",
    "s1_drafting": "stage1_plan",
    "s1_pending_ambiguity_resolution": "stage1_plan",
    "s1_pending_human_approval": "stage1_plan",
    "s1_plan_approved": "stage1_plan",
    "s2_implementing": "stage2_impl",
    "s3_review_pending": "stage3_review",
    "s3_fix_loop": "stage3_review",
    "s4_pr_open": "stage5_post_create",
    "s5_ci_pending": "stage5_post_create",
    "s5_ci_passed": "stage5_post_create",
    "s5_ci_failed": "stage5_post_create",
    "merged": "stage5_post_create",
}
# Canonical StageReached values (mirrors the Literal above) — used to short-
# circuit normalization so a valid value is never re-coerced.
_STAGE_REACHED_CANONICAL: frozenset[str] = frozenset(
    {
        "stage1_pre_flight",
        "stage1_plan",
        "stage2_impl",
        "stage3_review",
        "stage4a_merge_gate",
        "stage4b_pr_create",
        "stage5_post_create",
    }
)
# Tolerant fallback for a near-miss the producer emits WITHIN a known stage
# number (e.g. ``stage4_pr_creation`` instead of ``stage4b_pr_create``).
# stage_reached is informational (routing keys on ``status``), so a stray label
# must not fail the whole sentinel and discard completed work (#748). A value
# with a ``stage<1-5>`` prefix that is neither canonical nor a known alias is
# coerced to that stage's canonical value with a WARNING. Values with no
# ``stage<1-5>`` prefix (genuine garbage) still fall through and reject, to keep
# catching malformed payloads. The stage4 prefix maps to ``stage4b_pr_create``
# (the PR-creation substage) since that is where the observed drift occurs.
_STAGE_NUMBER_FALLBACK: dict[str, str] = {
    "stage1": "stage1_plan",
    "stage2": "stage2_impl",
    "stage3": "stage3_review",
    "stage4": "stage4b_pr_create",
    "stage5": "stage5_post_create",
}
ScopeTier = Literal["small", "large"]
PlanSource = Literal[
    "linear_existing",
    "github_issue_existing",
    "generated",
    "free_text",
    "none",
]
