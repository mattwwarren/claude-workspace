"""``TicketView``: the documented per-ticket view behind ``cw dev-queue show`` (#2691).

Output-only: built from a ``TicketTask`` plus the state around it (its bound
``Session``, the daemon roster, the lane config, the dispatch-tick event log)
and never persisted, so unlike the runtime models it is ``extra="forbid"``.
``cw schema show ticket-view`` prints its JSON schema.

Compatibility: adding a field is allowed; renaming or removing one bumps
``schema_version``.

Depends on ``cw.models.enums`` and, at runtime, on ``cw.lane_pause`` (a
pydantic/stdlib/``cw._util`` leaf that imports ``cw.models`` only under
``TYPE_CHECKING``, the same shape as ``cw.models.tasks``' runtime
``cw.review_finding_dispositions`` import). Imported by submodule path
(``from cw.models.ticket_view import TicketView``) and not re-exported from
``cw.models``.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Runtime (not TYPE_CHECKING) because ``DispatchView.lane_pause``'s annotation
# resolves at class-build time under ``from __future__ import annotations``.
# Safe against an import cycle only because ``cw.lane_pause`` imports nothing
# from ``cw.models`` at module scope -- see its module docstring. Precedent:
# ``cw.models.tasks``' ``FindingDisposition`` import.
from cw.lane_pause import LanePauseView
from cw.models.enums import QueueItemStatus, Stage

TICKET_VIEW_SCHEMA_VERSION = 1


class DispatchSource(StrEnum):
    """Where a pending row's dispatch skip reason came from."""

    ROW = "row"
    EVENT = "event"
    LAST_TICK = "last_tick"
    NONE = "none"


class NextCommand(BaseModel):
    """One runnable next step for the row as it stands.

    ``operator_only`` is the machine-readable form of the purpose's
    ``operator-only human gate`` label (#2760): true iff the purpose starts
    with that label.
    """

    model_config = ConfigDict(extra="forbid")

    command: str
    purpose: str
    operator_only: bool = Field(
        default=False,
        description=(
            "True when the command belongs to a human-kept gate the operator"
            " opted into: only the human operator runs it, never an agent or a"
            " script."
        ),
    )


class SessionView(BaseModel):
    """The cw ``Session`` the row is bound to (``TicketTask.session_id``).

    ``status`` is null when the row names a session that is no longer in
    state (pruned); every other field is then null too.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    status: str | None
    liveness_bucket: str | None
    in_roster: bool | None = Field(
        description=(
            "Whether the session's daemon worker is in the live roster; null"
            " when the roster could not be read or the session is not found."
        )
    )
    attention_state: str | None


class LastResultView(BaseModel):
    """The bound session's last sentinel result."""

    model_config = ConfigDict(extra="forbid")

    status: str | None
    source: str | None
    at: datetime | None = Field(
        description=(
            "The session's (else the row's) completion time; the sentinel"
            " itself carries no timestamp."
        )
    )


class PrView(BaseModel):
    """The row's PR as last hydrated; nothing here is fetched live."""

    model_config = ConfigDict(extra="forbid")

    url: str
    number: int | None
    state: str | None
    mergeable: str | None
    merge_state_status: str | None
    ci_ok: bool | None
    review_decision: str | None
    attention_state: str | None
    is_draft: bool | None
    hydrated_at: datetime | None = Field(
        description="When the PR state was last hydrated; null = never hydrated."
    )


class DispatchView(BaseModel):
    """Why a PENDING row is (or is not) being dispatched."""

    model_config = ConfigDict(extra="forbid")

    skip_reason: str | None
    source: DispatchSource
    as_of: datetime | None
    stale: bool
    backoff_until: datetime | None
    lane_paused: bool | None = Field(
        description="Effective lane pause; null when the client is not configured."
    )
    lane_pause: LanePauseView | None = Field(
        default=None,
        description=(
            "Why the lane is paused and how to resume it; null unless"
            " lane_paused is true."
        ),
    )
    lane_stats: dict[str, int] | None
    lane_occupants: list[dict[str, str]] | None


class MustFixOverrideView(BaseModel):
    """A recorded codex MUST_FIX override (the one approval with an actor)."""

    model_config = ConfigDict(extra="forbid")

    actor: str
    reason: str
    reviewed_sha: str
    recorded_at: datetime


class AttestationView(BaseModel):
    """The row's head-pinned review sign-off attestation (#3040), summarized."""

    model_config = ConfigDict(extra="forbid")

    head_sha: str
    engine: str | None
    reviewer_backend: str


class LargeTierReleaseView(BaseModel):
    """What clears the row's large-tier ship check, and the last rule used (#4209)."""

    model_config = ConfigDict(extra="forbid")

    mode: str = Field(description="approval, attestation or off.")
    source: str = Field(description="lane, client or default: which tier set it.")
    last_rule: str | None = Field(
        description=(
            "The rule the last finalize Step 4.0 run released or parked under"
            " (attestation_valid, approval_recorded, release_off, tier_small,"
            " park_<token>); null when that run recorded none."
        )
    )


class ApprovalView(BaseModel):
    """Approvals recorded on the row. There is no approver field: plan,
    review and signoff approvals do not record who approved."""

    model_config = ConfigDict(extra="forbid")

    plan_approved_at: datetime | None
    plan_approved_fingerprint: str | None
    scope_drift_approved_extra_files: list[str] | None
    scope_drift_approved_head: str | None
    must_fix_override: MustFixOverrideView | None
    # #3040: additive nested object; no existing field changed.
    review_attestation: AttestationView | None = None


class ScopeRecoveryActionView(BaseModel):
    """One zero-grant recovery open on a park, and the command that runs it."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["replan", "retry-original-plan"]
    command: str


class ScopeRecoveryView(BaseModel):
    """The recovery of an adopted ``plan_scope_drift`` park (#4042).

    ``park_token`` pins the park for ``recover-plan-scope-drift`` and for
    ``prerequisite --expected-park``; it confers no authority. ``actions`` may
    be empty: a blocker can still be bound before a retry is open. Live PR,
    daemon, checkout and merge facts are checked when a command runs.
    """

    model_config = ConfigDict(extra="forbid")

    park_token: str
    actions: list[ScopeRecoveryActionView]


class ScopeDecisionView(BaseModel):
    """Who decides a parked ``plan_scope_drift`` and what re-presenting costs (#3772).

    ``carried_paths`` are the paths a verified-looking grant already covers
    (display only: the view runs no git). ``new_paths`` are the park's paths,
    read best-effort from its details; ``next_action`` is the command that
    records the decision.
    """

    model_config = ConfigDict(extra="forbid")

    owner: Literal["operator", "human"]
    carried_paths: list[str]
    new_paths: list[str]
    next_action: str
    park_token: str | None = Field(default=None, exclude_if=lambda value: value is None)
    recovery: ScopeRecoveryView | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class FixAgentView(BaseModel):
    """The fix agent a row mid fix-loop handoff is waiting on (#3963).

    ``session`` is the fix session named by ``fix_dispatch_session_id``, in the
    same shape as the row's own ``session``; ``pending_dispatch`` is set while
    the handoff is recorded but no fix session exists yet.
    """

    model_config = ConfigDict(extra="forbid")

    pending_dispatch: bool = Field(
        description=(
            "True while the fix handoff is recorded and no fix session has been"
            " dispatched yet."
        )
    )
    session: SessionView | None = Field(
        description=(
            "The fix session named by fix_dispatch_session_id, in the same shape as"
            " session; null while the dispatch is pending. A null status means the"
            " session is no longer in state."
        )
    )


class TicketView(BaseModel):
    """One dev-queue row with the derived state an operator needs to act on it."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = TICKET_VIEW_SCHEMA_VERSION
    ticket_id: str
    client: str
    status: QueueItemStatus
    stage: Stage
    disposition: str | None
    blocked_reason: str | None
    # GitHub #2321: additive, no TICKET_VIEW_SCHEMA_VERSION bump.
    blocked_on_pr: int | None = Field(
        default=None, description="PR this held row waits on; null when none."
    )
    # GitHub #3634: additive, no TICKET_VIEW_SCHEMA_VERSION bump.
    blocked_on_repo: str | None = Field(
        default=None,
        description=(
            "owner/repo of a cross-repo blocked_on_pr; null for a same-repo"
            " reference or when none."
        ),
    )
    # #3772: additive, no TICKET_VIEW_SCHEMA_VERSION bump. Set only on a row
    # parked plan_scope_drift at IMPL; null otherwise.
    scope_decision: ScopeDecisionView | None = Field(
        default=None,
        description="Owner and next action for a plan_scope_drift park; else null.",
    )
    # #3963: additive, no TICKET_VIEW_SCHEMA_VERSION bump. Set only on a RUNNING
    # row mid fix-loop handoff; null otherwise.
    fix_agent: FixAgentView | None = Field(
        default=None,
        description=(
            "The fix agent a row mid fix-loop handoff is waiting on; null unless"
            " pending_fix_dispatch or fix_dispatch_session_id is set."
        ),
    )
    blocker_details: str | None = Field(
        description=(
            "Full blocker details from the bound session's last result;"
            " null when there is none or the session is gone."
        )
    )
    advisory_note: str | None
    lane: str
    priority: int
    scope_hint: str | None
    attempts: int
    unproductive_attempts: int
    attempt_ceiling: int | None = Field(
        description="Resolved attempt ceiling; null = the lane disables it."
    )
    session: SessionView | None
    last_result: LastResultView | None
    pr: PrView | None
    auto_merge_rearm_pr_url: str | None = Field(
        description="The PR whose auto-merge was disarmed, if a re-arm is owed."
    )
    auto_merge_rearm_owed_at: datetime | None = Field(
        description=(
            "When red-shipped recovery disarmed this PR's auto-merge and finalize "
            "became responsible for re-arming it; null when no re-arm is owed."
        )
    )
    stage_base_ref: str | None
    # #3779: additive, no TICKET_VIEW_SCHEMA_VERSION bump (same as the
    # blocked_on_repo precedent).
    base_branch: str | None = Field(
        default=None,
        description=(
            "The row's stored merge target (TicketTask.base_branch); null = the "
            "client's default branch. Not the resolved value."
        ),
    )
    dispatch: DispatchView | None = Field(
        description="Dispatch state; null unless the row is PENDING."
    )
    approval: ApprovalView | None = Field(
        description=(
            "Row-side approvals; null means none is recorded on the row."
            " Tracker-comment approvals are not mirrored onto the row."
        )
    )
    # #4209: additive, no TICKET_VIEW_SCHEMA_VERSION bump.
    large_tier_release: LargeTierReleaseView | None = Field(
        default=None,
        description="The row's large-tier release setting; null when not resolved.",
    )
    other_rows: int = Field(
        description="Other dev-queue rows for the same (ticket, client)."
    )
    created_at: datetime
    completed_at: datetime | None
    next: list[NextCommand]
