"""Reconcile cw session state with the native Claude daemon.

A cw session is "live" if its ``surface_ref`` appears in the roster
returned by ``claude agents --json``.  ``reconcile()`` is split into two
phases that run under ``sessions_lock`` (see ADR-0005):

**Detect phase** — pure classification, no state writes.
Each sweep calls a ``_detect_*`` helper that returns candidate objects.
``_emit_reap_proposed`` fires
:attr:`OrchestratorEventType.SESSION_REAP_PROPOSED`
for every proposal-worthy candidate whose :attr:`Session.reap_proposed_at`
is ``None``, stamping that field to deduplicate across ticks.

**Act phase** — gated by ``reap_policy`` (ADR-0006) where destructive.
Since the process-kill-timeout removal, no sweep dispositions a session off
elapsed time or transcript quietness:

- the **foreign-result** sweep (``stalled``) and **emitted-sentinel router**
  (``idle``) act only on positive completion evidence (a recorded terminal
  result / an emitted sentinel) — constructive, never a reap;
- the **phantom** sweep acts only on roster absence (the process is
  genuinely gone) and remains gated by ``reap_policy``
  (default ``signal_only``);
- the **liveness** sweep is signal-only: it latches transcript-staleness
  buckets, emits ``session.liveness_changed``, and pages the operator
  (``SESSION_NEEDS_ATTENTION``) when a live worker crosses the top bucket
  with no sentinel and no pending subagent — it never stops a daemon,
  reverts a task, or removes a worktree.

Destructive acts require either ``reap_policy: auto`` on the session's lane
*or* an explicit operator command (``cw doctor --reap``).

Lock note: act-phase helpers call ``save_state()`` directly — not
``mutate_state()`` (ADR-0005) — because ``_reconcile_locked()`` already
holds ``sessions_lock`` and re-acquiring the same per-open-fd flock would
self-deadlock (#387).  Serialisation against concurrent Stop-hook writes
is enforced by the held lock.  External calls an act phase decides on under
the lock -- daemon surface stops, review-recipe dispatch, the recipes' gh
calls (gate audit comments, reviewer request) -- are queued on a
caller-owned post-lock sink (``deferred``) and run by ``reconcile()`` after
the lock releases (#1229, #1232); the stop drain is capped per tick
(``MAX_STOP_JOBS_PER_TICK``, #2551); the mid-turn usage-limit stop is queued
the same way, after its session is closed (#2549).

Transient-outage guard: ``reconcile`` skips the act phase entirely when
``claude agents --json`` fails or returns an empty roster while
ACTIVE/IDLE sessions with surface refs exist — a hiccup must not mass-reap.
The roster is read lockless into a tick-scoped snapshot before
``sessions_lock`` (#2550); a stale or missing snapshot is treated like an
outage too, unconditionally: the tick skips every roster-dependent sweep.
A session spawned, resumed or bound within 15 s of the capture, or after it,
may have a ref the snapshot cannot list, so absence from it is never read as
death: the phantom check, concierge recipes 1 and 2 and the mid-turn
usage-limit act's stop all spare it (``session_may_postdate_roster``).

See ADR-0005 (single state lock) and ADR-0006 (reaping is gated by an
authority) for the invariants this module enforces.

This package was split out of a single ``reconcile.py`` module; the public
import surface (``from cw.reconcile import X``) is preserved here via
re-exports. Submodules:

- ``_shared`` — constants, dataclasses/enums, and cross-cutting leaf helpers.
- ``stalled`` — foreign-result completion sweep for headless sessions.
- ``idle`` — emitted-sentinel router (#578).
- ``fix_session_finished`` — completes a live FIX-purpose DAEMON session
  whose harness roster entry reports ``state == "done"`` and whose row still
  names it, after settle delays (#4034, ADR-0014 Clarification (#4034)); the
  existing fix-dispatch completions phase then unparks the row.
- ``idle_teammate_completion`` — completes a session whose result is already
  routed and that only idle teammates still hold open, from the roster status
  and the harness job state (#4597, ADR-0014 Clarification (#4597)).
- ``evidenced_completion`` — the shared act of a sweep that completes a live
  session on evidence: event, status, one save, then a post-lock stop (#4597).
- ``liveness`` — transcript-staleness bucket sweep + operator distress
  signal (RFC 0008 W2; signal-only, no disposition).
- ``liveness_page`` — leaf helpers for that signal's once-per-evidence-key
  dead-session page: last-record summary, dedup key, close/requeue commands
  and breadcrumb suffix, shared with doctor class-8 (#2153).
- ``permission_wait`` — signal-only page for a live worker waiting on a
  permission prompt, once per distinct request (#3957); never approves, stops
  or parks.
- ``routed_result_sessions`` — signal-only, page-once detector for live
  sessions stranded after a #2458 partial route already routed their result
  (#2524; never closes -- the operator does, via ``cw doctor --reap``).
- ``shipped_release`` — closes the stranded subset whose emitted ``shipped``
  result has its own OPEN or MERGED PR and a quiesced, session-bound drain
  stamp (#2715; evidence-triggered, fail-closed, not ``reap_policy``-gated;
  completes no row).
- ``lost_session_rows`` — parks a RUNNING row bound to a session with no
  record (``running_row_session_lost``) and pages, once, a RUNNING row with
  no session past the spawn grace (#2715; not ``reap_policy``-gated).
- ``usage_limit_mid_turn`` — roster-present usage-limit stop sweep (#2324;
  ``reap_policy``-gated revert or BLOCKED_ON_USER park, plus lockout arm).
- ``phantom`` — phantom (dead-surface) sweep.
- ``tasks`` — dev-queue revert backstops and timed-out-merged completion.
- ``unowned_running`` — adopts a RUNNING row whose launched session was never
  stamped on it, from the worktree's ``cw-context.json`` (#2591;
  constructive, not ``reap_policy``-gated); otherwise parks or reverts an
  unbound row whose claiming process is gone and that no worker owns
  (NO_OWNER, ``reap_policy``-gated), or pages once one whose ownership cannot
  be confirmed (#3328).
- ``unowned_running_acts`` — that sweep's candidates, claim-context reader and
  NO_OWNER / UNCONFIRMABLE acts (#3328).
- ``unowned_running_text`` — that sweep's operator texts, stored note and
  event payloads, pure (#3328).
- ``deferred`` — the post-lock job sink (``DeferredReconcileJobs``,
  ``PostLockJob``, ``defer_surface_stop``, ``run_post_lock_jobs``) that
  carries the act phases' daemon stops and the recipes' gh calls out of
  ``sessions_lock`` (#1232); the stop drain is capped per tick (#2551).
- ``prepasses`` — the lockless pre-lock captures ``reconcile`` runs before
  ``sessions_lock`` (gh merge state, codex clean probes, plan prefetch,
  dirty checks, then shipped/drift/scope and harvest facts; #2896), after
  which core refreshes the daemon-roster snapshot last (#2550).
- ``roster_snapshot`` — the tick-scoped lockless ``claude agents --json``
  capture (``RosterSnapshot``), shared by the dirty-check pre-pass and the
  final pre-lock refresh, and its fail-closed in-lock lookup
  (``lookup_roster``; #2550).
- ``roster_skip_streak`` — counts consecutive ticks a stale or missing
  snapshot skipped and pages the operator once per streak
  (``roster_skip_streak`` attention event; in-process edge latch, #3335).
- ``locked_sweeps`` — the in-lock sweep wiring ``_reconcile_locked`` calls
  straight-line: the pre-guard and post-guard sweep groups and the terminal
  backstops (#2896).
- ``core`` — ``reconcile`` / ``_reconcile_locked`` orchestration: the single
  ``sessions_lock`` acquisition, the roster snapshot lookup and outage guard, the
  phantom tail and the post-lock drain.
"""

from __future__ import annotations

from cw.reconcile._shared import (
    _CAUSE_IDLE_STALL,
    _CAUSE_USAGE_LIMIT,
    _DANGLING_TOOL_USE_REASON,
    _DIRTY_WORKTREE_REASON,
    _DISPATCH_LOOP_STALE_REASON,
    _FINALIZE_BLOCKED_REASON,
    _FIX_LOOP_AWAIT_DEADLINE_EXCEEDED_REASON,
    _FRESHNESS_BLOCK_ESCALATED_REASON,
    _GH_CHECK_BLOCKED_REASON,
    _MAIN_CHECKOUT_DRIFT_REASON,
    _NEEDS_SALVAGE_REASON,
    _NEVER_CLAIMED_COMPLETION_REASON,
    _SALVAGE_KIND_GIT_STATE,
    _SALVAGE_SKIP_ESCALATED_REASON,
    _SALVAGE_SKIP_REASON,
    _SALVAGE_TERMINAL_STATUSES,
    _SESSION_UNRESPONSIVE_REASON,
    _SILENTLY_IDLE_REASON,
    _STAGE_REVIEW_COMPLETE,
    _STALLED_CAP_PARKED_REASON,
    _STOPPED_WITHOUT_SENTINEL_REASON,
    _UNCONSUMED_QUEUE_NOTIFICATION_REASON,
    _UNRESOLVED_SUBAGENT_SPAWN_REASON,
    _USAGE_LIMITED_MID_TURN_REASON,
    _VALIDATION_FAILED_MAX_ATTEMPTS,
    AUTO_DEV_LABEL_PREFIX,
    SPAWN_GRACE_SECONDS,
    TRANSCRIPT_LIVENESS_WINDOW_SECONDS,
    DanglingToolUseEvidence,
    ProposedAction,
    ReapCandidate,
    ReconcileReport,
    SentinelRouteOutcome,
    UsageLimitDetection,
    _apply_salvaged_completion,
    _apply_sentinel_to_task,
    _backfill_claude_session_ids,
    _claude_agents_json,
    _csid_from_transcript,
    _detect_dangling_tool_use,
    _detect_post_review_clean,
    _detect_provider_overload,
    _detect_unconsumed_queue_notification,
    _detect_usage_limit,
    _emit_reap_proposed,
    _has_terminal_sentinel,
    _is_headless,
    _locate_session_transcript,
    _looks_like_daemon_outage,
    _parse_any_sentinel_from_transcript,
    _read_unresolved_subagent_spawn,
    _route_stopped_without_sentinel,
    _salvage_terminal_result,
    _sentinel_partial_route_consumed,
    _session_project_dir,
    _stamp_sentinel_partial_route_consumed,
    _transcript_age_seconds,
    _transcript_recently_active,
    _unresolved_subagent_spawn_age_seconds,
    _worktree_dirty_reason_by_path,
    compute_drift,
    find_live_sessions_for_ticket,
    find_running_task_for_session,
    holds_staged_emit_result,
    impl_branch_verdicts_for_session,
    resolve_attempt_ceiling,
    resolve_reap_policy,
    ticket_id_for_session,
)
from cw.reconcile.abandoned_exit import (
    park_gate_open,
    park_on_abandoned_exit_open,
    resolve_park_on_abandoned_exit_enabled,
)
from cw.reconcile.concierge import (
    DEFAULT_CONCIERGE_RECOVERIES,
    RECIPE_CANCELLED_ROW_RESTORE,
    RECIPE_FALSE_PARK_REQUEUE,
    RECIPE_PARK_MARKER_POISON_CLEAR,
    ConciergeCandidate,
    resolve_concierge_recipe_enabled,
    run_concierge_recoveries,
)
from cw.reconcile.core import (
    _reconcile_locked,
    reconcile,
)
from cw.reconcile.escalation import (
    ESCALATION_PARK_MINUTES,
    run_escalation_sweep,
)
from cw.reconcile.idle import (
    _act_on_idle_candidates,
    _detect_idle_candidates,
)
from cw.reconcile.liveness import (
    LivenessCandidate,
    _act_on_liveness_candidates,
    _classify_liveness_bucket,
    _detect_liveness_candidates,
    record_session_liveness_changes,
)
from cw.reconcile.local import (
    _act_on_local_harvest_candidates,
    _detect_local_harvest_candidates,
)
from cw.reconcile.locked_sweeps import _verify_supervisor_session_id
from cw.reconcile.main_drift import (
    _act_on_main_drift_candidates,
    _detect_main_drift_candidates,
)
from cw.reconcile.phantom import (
    _act_on_phantom_candidates,
    _detect_phantom_candidates,
)
from cw.reconcile.stale_dispatch_watch import (
    register_stale_dispatch_watched_prs,
)
from cw.reconcile.stalled import (
    _act_on_stalled_candidates,
    _detect_stalled_candidates,
)
from cw.reconcile.tasks import (
    complete_timed_out_merged_tasks,
    park_terminal_sibling_tasks,
    release_stale_gated_tasks,
    revert_completed_silent_tasks,
    revert_timed_out_tasks,
)
from cw.reconcile.usage_limit_mid_turn import detect_and_park_mid_turn_usage_limits

__all__ = [
    "AUTO_DEV_LABEL_PREFIX",
    "DEFAULT_CONCIERGE_RECOVERIES",
    "ESCALATION_PARK_MINUTES",
    "RECIPE_CANCELLED_ROW_RESTORE",
    "RECIPE_FALSE_PARK_REQUEUE",
    "RECIPE_PARK_MARKER_POISON_CLEAR",
    "SPAWN_GRACE_SECONDS",
    "TRANSCRIPT_LIVENESS_WINDOW_SECONDS",
    "_CAUSE_IDLE_STALL",
    "_CAUSE_USAGE_LIMIT",
    "_DANGLING_TOOL_USE_REASON",
    "_DIRTY_WORKTREE_REASON",
    "_DISPATCH_LOOP_STALE_REASON",
    "_FINALIZE_BLOCKED_REASON",
    "_FIX_LOOP_AWAIT_DEADLINE_EXCEEDED_REASON",
    "_FRESHNESS_BLOCK_ESCALATED_REASON",
    "_GH_CHECK_BLOCKED_REASON",
    "_MAIN_CHECKOUT_DRIFT_REASON",
    "_NEEDS_SALVAGE_REASON",
    "_NEVER_CLAIMED_COMPLETION_REASON",
    "_SALVAGE_KIND_GIT_STATE",
    "_SALVAGE_SKIP_ESCALATED_REASON",
    "_SALVAGE_SKIP_REASON",
    "_SALVAGE_TERMINAL_STATUSES",
    "_SESSION_UNRESPONSIVE_REASON",
    "_SILENTLY_IDLE_REASON",
    "_STAGE_REVIEW_COMPLETE",
    "_STALLED_CAP_PARKED_REASON",
    "_STOPPED_WITHOUT_SENTINEL_REASON",
    "_UNCONSUMED_QUEUE_NOTIFICATION_REASON",
    "_UNRESOLVED_SUBAGENT_SPAWN_REASON",
    "_USAGE_LIMITED_MID_TURN_REASON",
    "_VALIDATION_FAILED_MAX_ATTEMPTS",
    "ConciergeCandidate",
    "DanglingToolUseEvidence",
    "LivenessCandidate",
    "ProposedAction",
    "ReapCandidate",
    "ReconcileReport",
    "SentinelRouteOutcome",
    "UsageLimitDetection",
    "_act_on_idle_candidates",
    "_act_on_liveness_candidates",
    "_act_on_local_harvest_candidates",
    "_act_on_main_drift_candidates",
    "_act_on_phantom_candidates",
    "_act_on_stalled_candidates",
    "_apply_salvaged_completion",
    "_apply_sentinel_to_task",
    "_backfill_claude_session_ids",
    "_classify_liveness_bucket",
    "_claude_agents_json",
    "_csid_from_transcript",
    "_detect_dangling_tool_use",
    "_detect_idle_candidates",
    "_detect_liveness_candidates",
    "_detect_local_harvest_candidates",
    "_detect_main_drift_candidates",
    "_detect_phantom_candidates",
    "_detect_post_review_clean",
    "_detect_provider_overload",
    "_detect_stalled_candidates",
    "_detect_unconsumed_queue_notification",
    "_detect_usage_limit",
    "_emit_reap_proposed",
    "_has_terminal_sentinel",
    "_is_headless",
    "_locate_session_transcript",
    "_looks_like_daemon_outage",
    "_parse_any_sentinel_from_transcript",
    "_read_unresolved_subagent_spawn",
    "_reconcile_locked",
    "_route_stopped_without_sentinel",
    "_salvage_terminal_result",
    "_sentinel_partial_route_consumed",
    "_session_project_dir",
    "_stamp_sentinel_partial_route_consumed",
    "_transcript_age_seconds",
    "_transcript_recently_active",
    "_unresolved_subagent_spawn_age_seconds",
    "_verify_supervisor_session_id",
    "_worktree_dirty_reason_by_path",
    "complete_timed_out_merged_tasks",
    "compute_drift",
    "detect_and_park_mid_turn_usage_limits",
    "find_live_sessions_for_ticket",
    "find_running_task_for_session",
    "holds_staged_emit_result",
    "impl_branch_verdicts_for_session",
    "park_gate_open",
    "park_on_abandoned_exit_open",
    "park_terminal_sibling_tasks",
    "reconcile",
    "record_session_liveness_changes",
    "register_stale_dispatch_watched_prs",
    "release_stale_gated_tasks",
    "resolve_attempt_ceiling",
    "resolve_concierge_recipe_enabled",
    "resolve_park_on_abandoned_exit_enabled",
    "resolve_reap_policy",
    "revert_completed_silent_tasks",
    "revert_timed_out_tasks",
    "run_concierge_recoveries",
    "run_escalation_sweep",
    "ticket_id_for_session",
]
