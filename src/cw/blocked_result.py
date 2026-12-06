"""Typed blocked ``AutoDevResult`` construction shared by the codex lanes and reconcile.

Why a module of its own: ``make_blocked``, ``resolve_tier`` and the fixed
blocked-result fields were defined in ``cw.local_runner``, which the codex
executors, the stage-verification helpers and the reconcile harvest all
imported for them. This leaf depends only on ``cw.auto_dev_result``, so none of
those consumers needs the aider runner (RFC 0005 F3) to build a blocked result.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from cw.auto_dev_result import (
    AutoDevResult,
    Blocker,
    Health,
    Review,
    Scope,
    ScopeTier,
    StageReached,
)

if TYPE_CHECKING:
    from pathlib import Path

BLOCKED_RESULT_SCHEMA_VERSION: Literal[4] = 4

# --- Reason-string constants (exported for tests and callers) ---
UNEXPECTED_ERROR = "unexpected_error"
LIVENESS_UNAVAILABLE = "liveness_unavailable"

# --- Shared fixed constants for ALL blocked paths ---
# scope.tier="small" and lines_actual=0 satisfy the stage2_impl post-impl
# invariants (scope.tier and lines_actual must both be non-null after impl).
_blocked_scope = Scope(
    tier="small",
    files=0,
    lines_estimate=0,
    lines_actual=0,
    # TODO: forbidden-area config for local backend is a follow-on (no model today)
    forbidden_touched=False,
)
_FIXED_HEALTH = Health(
    lowest_agent_confidence="LOW",
    any_incomplete_risk=True,
    recommendation="EXIT_FOR_HUMAN_REVIEW",
)
_FIXED_REVIEW = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
LOCAL_EXECUTOR_FAILURE_ACTION = "user_resolve_local_executor_failure"
_FIXED_NEXT_ACTIONS: list[str] = [LOCAL_EXECUTOR_FAILURE_ACTION]
# §3.3 stage-coupled invariant (auto_dev_result/schema): a pre-impl
# stage_reached requires scope.lines_actual to be null, a post-impl one
# requires it non-null, so make_blocked flips the fixed scope for these (#2512).
_PRE_IMPL_STAGE_MARKERS: tuple[StageReached, ...] = ("stage1_plan", "stage1_pre_flight")


def resolve_tier(scope_hint: str | None) -> ScopeTier:
    """Map task.scope_hint to a valid ScopeTier, defaulting to 'small'.

    Non-ship-path callers only; ship-path gates use
    ``plan_files.resolve_review_scope_tier``.
    """
    if scope_hint == "large":
        return "large"
    return "small"


def make_blocked(
    *,
    ticket_id: str,
    worktree: Path,
    reason: str,
    details: str = "",
    retry_eligible: bool | None = None,
    retry_delay_seconds: int | None = None,
    stage_reached: StageReached = "stage2_impl",
    next_actions: list[str] | None = None,
) -> AutoDevResult:
    """Return a typed blocked AutoDevResult for any LocalExecutor failure mode.

    ``next_actions`` defaults to the LocalExecutor label but callers outside
    that subsystem should pass their own (#1835).

    The ``stage2_impl`` default is correct only for IMPL-stage callers (aider is
    IMPL-only); a multi-stage caller must pass
    ``opencode_runner.stage_entry_marker(...)`` or it mis-stages the failure
    (#2512). A pre-impl marker nulls ``scope.lines_actual`` (§3.3), mirroring
    ``opencode_runner.make_blocked``.
    """
    scope = (
        _blocked_scope.model_copy(update={"lines_actual": None})
        if stage_reached in _PRE_IMPL_STAGE_MARKERS
        else _blocked_scope
    )
    return AutoDevResult(
        schema_version=BLOCKED_RESULT_SCHEMA_VERSION,
        ticket_id=ticket_id,
        status="blocked",
        stage_reached=stage_reached,
        scope=scope,
        plan_source="none",
        review=_FIXED_REVIEW,
        health=_FIXED_HEALTH,
        blocker=Blocker(
            stage=stage_reached,
            reason=reason,
            details=details,
            retry_eligible=retry_eligible,
            retry_delay_seconds=retry_delay_seconds,
        ),
        next_actions=(
            next_actions
            if next_actions is not None
            else (
                ["manual_intervention"]
                if stage_reached == "stage1_pre_flight"
                else _FIXED_NEXT_ACTIONS.copy()
            )
        ),
        worktree_path=str(worktree),
    )
