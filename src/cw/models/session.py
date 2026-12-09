"""Session models: LocalLivenessHandle, Session.

Depends only on ``cw.models.enums`` and ``cw.models.usage``. See
``cw.models.__init__`` for DAG order.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from cw.models.enums import (
    CompletionReason,
    LastResultSource,
    LivenessBucket,
    ReapReason,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
    Stage,
)
from cw.models.usage import SessionUsage

# The fire-and-forget backends that record a LocalLivenessHandle ("aider" is a
# legacy persisted value from the removed aider backend, #3995, and the default
# for handles that predate the field). A narrow subset of
# cw.executor_diagnostics.ExecutorName, defined here because that
# module imports cw.config (which imports cw.models) — importing it would
# break this package's DAG-leaf property. "codex" (RFC 0014 A1, #2387) is
# harvested by an audited clean-requeue gate, not a result synthesizer.
LocalLivenessBackend = Literal["aider", "opencode", "codex"]

DEFAULT_LOCAL_LIVENESS_BACKEND: LocalLivenessBackend = "aider"


def new_session_id() -> str:
    """Return a fresh cw session id (8 hex chars), the ``Session.id`` default.

    Public so a caller can choose the id before the session exists, e.g.
    ``cw orchestrator-start`` names its per-session MCP config file by it
    (#3170) and passes it to :func:`cw.spawn.spawn_create_impl`.
    """
    return uuid4().hex[:8]


class LocalLivenessHandle(BaseModel):
    """Process-liveness handle for a fire-and-forget subprocess (RFC 0005 F3).

    Binds a PID to its process creation-time (nanoseconds, epoch-relative —
    ``psutil.Process(pid).create_time()``, see GitHub #921) captured at spawn.
    The start-time pin lets harvest detection reject a recycled PID: a dead
    PID reassigned to an unrelated process re-reads a different start-time, so
    the session is treated as dead (harvested) rather than falsely observed
    alive. ``backend`` names the executor that launched the process and selects
    the harvest-time result synthesizer (#2369) — or, for ``"codex"``, the
    crash-orphan requeue-or-park branch that synthesizes no result (#2387).
    Frozen — an immutable snapshot. See GitHub #888.
    """

    model_config = ConfigDict(frozen=True)

    pid: int
    start_time_ns: int
    backend: LocalLivenessBackend = DEFAULT_LOCAL_LIVENESS_BACKEND


class Session(BaseModel):
    """A tracked Claude Code session."""

    # NOT extra=forbid — persisted/runtime state, see #1200
    id: str = Field(default_factory=new_session_id)
    name: str  # Human-readable: "client-a/impl"
    client: str
    purpose: SessionPurpose
    status: SessionStatus = SessionStatus.ACTIVE
    origin: SessionOrigin = SessionOrigin.USER
    workspace_path: Path
    worktree_path: Path | None = None
    branch: str | None = None
    surface_ref: str | None = None
    claude_session_id: str | None = None
    auto_backgrounded: bool = False
    # #3789: set only by ``cw orchestrator-start`` (never inferred from name,
    # prompt or purpose). A registered orchestrator is exempt from
    # counts_toward_client_ceiling. Defaulted, so old rows load False and no
    # schema version bump is needed (precedent: #2437).
    is_orchestrator: bool = False
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    idle_at: datetime | None = None
    # Consecutive idle-watchdog observations where this session failed liveness
    # checks; reset on recovery; session is dispositioned (reaped/parked/
    # git-salvaged) only when it reaches OrchestratorConfig.idle_confirm_observations.
    # See GitHub #545.
    idle_observation_count: int = 0
    # Consecutive salvage-skip count for the per-session attention latch
    # (closes #974). Incremented each time this session is skipped via
    # ProposedAction.SKIP_PARKED (SESSION_SALVAGE_SKIPPED); reset to 0 on
    # recovery (any non-SKIP_PARKED detect-phase disposition). Same
    # reset-on-recovery latch shape as idle_observation_count above.
    consecutive_salvage_skips: int = 0
    # Consecutive post-budget park-vetoes for this session (closes #1445).
    # Incremented once each time the stalled sweep's liveness veto suppresses
    # a wall-clock-budget / retry-cap park while the transcript is still LIVE;
    # once it reaches OrchestratorConfig.park_veto_cap the veto stops firing
    # and the pending park proceeds. Never explicitly reset: every pipeline
    # episode constructs a brand-new Session object (spawn/resume never reuse a
    # retired one), so a fresh episode starts back at 0 for free. Same
    # per-session latch shape as consecutive_salvage_skips above.
    consecutive_park_vetoes: int = 0
    # Consecutive sentinel-stage-mismatch veto count for this session (closes
    # #1449). Incremented once each time the phantom sweep's already_refused ->
    # CRASH_COMPLETE fall-through is suppressed by _sentinel_mismatch_veto_candidate
    # while the transcript is still LIVE; once it reaches
    # OrchestratorConfig.sentinel_mismatch_veto_cap the veto stops firing and the
    # pending crash proceeds. Never explicitly reset: every pipeline episode
    # constructs a brand-new Session object, so a fresh episode starts back at 0
    # for free. Same per-session latch shape as consecutive_park_vetoes above.
    consecutive_sentinel_mismatch_vetoes: int = 0
    backgrounded_at: datetime | None = None
    resumed_at: datetime | None = None
    # #3339 — stamped under sessions_lock at the moment a fresh-spawn row that
    # carries a surface_ref is appended to state (after spawn_bg and its
    # roster-registration poll returned). started_at is stamped earlier, at
    # Session() creation, and must not move: it floors transcript location and
    # event reads. None for older sessions and for resumes (resumed_at covers
    # those). Read only by session_may_postdate_roster. No schema bump: the
    # field is defaulted (precedent #2437).
    surface_bound_at: datetime | None = None
    completed_reason: CompletionReason | None = None
    completed_at: datetime | None = None
    # Durable task disposition for a recovery path that may crash after this
    # session is closed but before its owning task is transitioned.  Currently
    # used by the codex harvest park; the completed-session backstop consumes
    # it instead of silently reverting the task to PENDING.
    recovery_disposition: str | None = None
    recovery_reason: str | None = None
    # Reason written at each reap site so the queue-events bus server can
    # include it in queue.session_reaped notifications. Finer-grained than
    # CompletionReason — see ReapReason and GitHub #380. None for sessions
    # not reaped by reconcile (e.g. user-backgrounded or /session-done'd).
    reap_reason: ReapReason | None = None
    # Stamped in-place (under sessions_lock, NOT via mutate_state — self-deadlock
    # risk per ADR-0006 invariant 2) when SESSION_REAP_PROPOSED is emitted for
    # this session. Dedup guard: _emit_reap_proposed skips sessions already
    # stamped. See GitHub #555.
    reap_proposed_at: datetime | None = None
    # Dispatch lane this session was spawned into. Stamped by spawn_create_impl
    # when called from the dispatch loop (GitHub #594). None for sessions
    # spawned outside the queue (interactive, plan, cli). Stored for
    # observability; occupancy counting remains task-join based (ADR-0006).
    lane: str | None = None
    parent_session_id: str | None = None
    worker_session_ids: list[str] = Field(default_factory=list)
    # Sentinel-block summary parsed from a headless /auto-dev worker's stdout
    # at completion time. ``None`` for any session that didn't run headless or
    # whose stdout could not be parsed. Stored as a raw dict (rather than the
    # AutoDevResult Pydantic model) so the persisted state file remains
    # readable when the result schema bumps independently of cw's CW_STATE
    # schema. See ``cw.auto_dev_result`` for the parser.
    last_result: dict[str, Any] | None = None
    # Total USD cost for this session's auto-dev run. Populated by
    # signal_stop from AutoDevResult.cost_usd. None when cost data
    # was not emitted by the producer. See GitHub issue #124.
    cost_usd: float | None = None
    # Per-model cost breakdown for this session. Populated via the SDK
    # orchestrator path (post-#116). None when not available.
    cost_breakdown: dict[str, float] | None = None
    # RFC 0005 A1 — dormant; tracks which pipeline stage spawned this session.
    # None for sessions not spawned by the staged pipeline (GitHub #612).
    stage: Stage | None = None
    # RFC 0005 F3 — process-liveness handle for a fire-and-forget opencode or
    # codex subprocess (a persisted "aider" backend value is legacy, #3995). Set
    # when the executor's spawn() launches the process and leaves the session
    # ACTIVE; reconcile/local harvest reads it to detect the dead process.
    # None for every session without such a process (surface_ref-backed
    # sessions use daemon-roster liveness). See #888.
    local_liveness: LocalLivenessHandle | None = None
    # RFC 0008 W2 — latched transcript-staleness bucket, edge-triggered by
    # cw.reconcile.liveness on each crossing (no per-observation counter, unlike
    # idle_observation_count above). Session.stage is NOT used to resolve the
    # per-stage floor; the owning TicketTask.stage is (see
    # cw.reconcile.liveness._detect_liveness_candidates). See GitHub #1001.
    liveness_bucket: LivenessBucket = LivenessBucket.LIVE
    # RFC 0008 W2 re-evaluation cadence (#1858, #2153) — when a session still
    # latched at STALE_45M is next re-evaluated for the dead-session page. None
    # until the first page; re-armed to
    # now + config.liveness_attention_renotify_interval_minutes on every page
    # AND every deduped re-evaluation. A re-evaluation pages again only when
    # the evidence key below changed. Cleared when the session's bucket
    # recovers below STALE_45M. Schema v18.
    liveness_attention_next_eligible_at: datetime | None = None
    # #2153 — dedup latch for the dead-session page: the evidence key
    # (paused_status | staleness-basis timestamp | owned row status) the last
    # page fired on, stamped with that page and cleared when the bucket leaves
    # STALE_45M. A due re-evaluation with an equal key only re-arms. No schema
    # bump: the field is defaulted (precedent #2437).
    liveness_attention_evidence_key: str | None = None
    # #3957 permission-wait page latch: the redacted, truncated ``needs`` the
    # last page fired on (``unreported request`` when unreadable). Cleared when
    # the roster no longer shows a permission wait. No schema bump: defaulted.
    permission_wait_paged_needs: str | None = None
    # RFC 0012 S2 — provenance of last_result: which mechanism wrote it
    # (cw result emit, the Stop hook harvest, an executor's direct write, git
    # synthesis, or transcript salvage). Stamped by the emit_result_locked
    # door on every successful write; None = pre-migration (no writer has
    # stamped a source yet). See GitHub #1456.
    last_result_source: LastResultSource | None = None
    # RFC 0018 C4 (#3063) — per-stage and per-model token totals plus an
    # availability state, recorded for non-claude stage turns, and for a
    # claude-native session completed by the Stop hook (#4101, read from its
    # transcript). None means unknown, not zero: any other completer, or a
    # session older than schema v20. Never a stand-in for cost_usd.
    usage: SessionUsage | None = None


def session_statuses_by_id(sessions: Iterable[Session]) -> dict[str, SessionStatus]:
    """Map each session id to its status: the evidence for lane-slot occupancy.

    GitHub #3774. ``occupies_lane_slot`` takes this map so a parked row whose
    worker has finished frees its slot. Build it once per consumer scope and
    pass it to every occupancy call in that scope. Not re-exported from
    ``cw.models``.
    """
    return {s.id: s.status for s in sessions}


def counts_toward_client_ceiling(session: Session, client_name: str) -> bool:
    """True when *session* occupies one of *client_name*'s dispatch-ceiling slots.

    The one definition of the per-client ceiling count (#2524): a DAEMON
    session of that client that is ACTIVE or IDLE. Session-based by design --
    a pre-existing DAEMON session is real host load whether or not a queue row
    tracks it -- so ``cw dev-queue status`` can name the sessions no occupied
    row owns. A session registered as an orchestrator (#3789,
    ``Session.is_orchestrator``) is idle host load by design and does not
    count; an unregistered DAEMON session still counts, so a leaked worker
    stays visible. Shared by ``cw.dispatch.tick._client_tick_snapshot``,
    ``cw.dispatch.gating.usage_limit._emit_usage_limit_skip_events`` and that status
    annotation, so the three counts cannot drift.
    """
    return (
        session.client == client_name
        and session.origin == SessionOrigin.DAEMON
        and session.status in (SessionStatus.ACTIVE, SessionStatus.IDLE)
        and not session.is_orchestrator
    )
