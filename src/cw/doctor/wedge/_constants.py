"""Wedge-class and park-disposition constants for ``cw.doctor.wedge``.

The ``wedge/...`` class strings the detectors stamp onto findings and the
reap keys off, the park dispositions the BLOCKED_ON_USER detector and collapse
exclude, and :data:`_LOGGER_NAME`, the pinned logger name every logging
submodule of this package uses. Imports nothing from its siblings: the root of
the package's layering. Split out of the flat ``doctor/wedge.py`` (#2164).
"""

from __future__ import annotations

from cw.auto_dev_result import PAUSED_FOR_USER_INPUT_STATUSES
from cw.dev_queue.dispositions import (
    ADOPT_PR_STATE_UNKNOWN_DISPOSITION,
    ADOPTED_HEAD_DRIFT_DISPOSITION,
    AWAITING_CI_EVIDENCE_DISPOSITION,
    BINDING_TOOL_MISSING_DISPOSITION,
    BINDING_UNBOUND_DISPOSITION,
    BINDING_UNREACHABLE_DISPOSITION,
    FINALIZE_GATE_HELD_DISPOSITION,
    GATE_NOT_RUN_DISPOSITION,
    GATE_TIMEOUT_DISPOSITION,
    LEGACY_ADOPT_PR_NOT_GREEN_DISPOSITION,
    PLAN_COPY_WRITE_FAILED_DISPOSITION,
    REVIEW_APPROVAL_GATE_DISPOSITION,
    REVIEW_CAPABILITY_UNMET_DISPOSITION,
    REVIEW_ENGINE_UNSUPPORTED_DISPOSITION,
    STAGE_STOP_HELD_DISPOSITION,
    STAGE_STOP_UNENFORCEABLE_DISPOSITION,
    STALE_DISPATCH_GATE_DISPOSITION,
    WORKTREE_SETUP_FAILED_DISPOSITION,
)
from cw.models import DispatchSkipReason
from cw.models.enums import DEPENDENCY_HOLD_DISPOSITION

# Pinned logger name for every record this package emits. Deliberately a
# literal, not ``__name__``: the pre-split ``doctor/wedge.py`` logged under
# this name, and anything filtering/configuring logging by exact logger name
# must keep seeing it after the package split (#2164).
_LOGGER_NAME = "cw.doctor.wedge"

# Wedge class for BLOCKED_ON_USER tasks whose sessions are dead (OOM/crash path).
_WEDGE_BLOCKED_DEAD_SESSION = "wedge/blocked-on-user-dead-session"

# Wedge class for BLOCKED_ON_USER tasks parked terminal_sibling (#2100): a
# duplicate row minted by a lock-contention race for a ticket whose real row
# already reached a terminal status (see
# ``cw.reconcile.tasks.park_terminal_sibling_tasks``). Deliberately distinct
# from ``_WEDGE_BLOCKED_DEAD_SESSION`` above: that class's remedy (revert the
# oldest blocked row to PENDING) has nothing to revert THIS row to — the
# ticket's real row already finished — so reverting it just gets it re-parked
# terminal_sibling on the very next reconcile pass, a silent ping-pong. Both
# the class-5 detector and ``_collapse_blocked_on_user_tasks`` exclude this
# disposition outright (see ``_is_terminal_sibling_park``) so a row can only
# ever surface here, with CANCEL — never a PENDING revert — as its --reap
# remedy (``_cancel_terminal_sibling_parks``).
_WEDGE_TERMINAL_SIBLING = "wedge/terminal-sibling-park"

# Dispositions marking a park that waits on a HUMAN, not on a wedge (#1653):
# the four sentinel statuses stamped verbatim onto the task at park time.
# A human-gated park's worker has legitimately exited, so the dead-session
# heuristic matches every one of them — but reverting one to PENDING
# mechanically re-dispatches a ticket with zero new information and produces
# the identical park (observed: 10 retries at a fixed cadence, ~20.5h, ending
# in manual queue removal). These parks are released by an operator verb
# (requeue/approve) or a gate recipe reading fresh tracker state, never by
# the reap path. Sourced from the schema constant so the sets cannot drift.
_HUMAN_GATED_PARK_DISPOSITIONS: frozenset[str] = PAUSED_FOR_USER_INPUT_STATUSES

# A dirty-worktree park (#425/#2114) is the same shape: session_id is None by
# construction (the pre-spawn guard in dispatch/claim.py never spawned one;
# the reconcile paths clear it), so the dead-session heuristic always matches
# it -- but reverting it to PENDING re-claims the same stale worktree, which
# re-derives the same park and, before #2114, charged another attempt each
# time. Its remedy is an operator reading the breadcrumb (which now names the
# predicate and base ref) and committing, pushing, or removing the tree, then
# `cw dev-queue requeue`; never the reap path. Kept as a local literal rather
# than added to the schema set above, which enumerates sentinel statuses.
_DIRTY_WORKTREE_DISPOSITION = "dirty_worktree"

# Operator-gated parks (#2730): deliberate holds that wait on an operator
# verb, not a wedge. finalize_gate_held and stale_dispatch_gate are released
# by `cw dev-queue` gate verbs; attempt_cap_blocked parks a ticket whose
# unproductive-attempt ceiling is reached. Each row looks "dead" to the
# class-5 heuristic (its worker exited or never spawned), but the reap's
# PENDING revert just re-derives the same park on the next dispatch pass, or
# re-dispatches a ticket that already has a PR. The RFC 0016 adoption parks
# (#2943: adopted_head_drift, adopt_pr_state_unknown, plus the read-only legacy
# adopt_pr_not_green a v1.87.0 queue may still hold, #2944) wait on the
# operator's `cw dev-queue requeue` (with --repin-adopted-head for drift); a
# reap revert would dispatch an adopted PR at an unreviewed head or while still
# red. The claim-time review-approval park (#2773) waits on the operator's
# `cw dev-queue requeue --stage review`; a reap revert would re-dispatch a
# large-tier finalize that the gate refuses. The pre-dispatch tracker-MCP gate
# park (#2442, #3055) waits on the operator fixing the branch settings file or
# the backend's MCP config and running `cw dev-queue requeue`; no session ever
# ran, so a reap revert would only re-derive the same park. The reuse-path
# gate-timeout park (#3372) waits on the orchestrator running the timed-out
# gate by hand, `gate-pass record` and `cw dev-queue requeue`; a reap revert
# would re-run finalize and time the same gate out again. The CI-evidence park
# (#3618) waits on mapped CI checks and `cw dev-queue requeue`; a reap revert
# would re-run finalize against the same unfinished checks. It is not
# human-gated and not escalation-eligible. Sourced from the owning constants
# so the strings cannot drift.
_OPERATOR_GATED_PARK_DISPOSITIONS: frozenset[str] = frozenset(
    {
        FINALIZE_GATE_HELD_DISPOSITION,
        STALE_DISPATCH_GATE_DISPOSITION,
        # #2321: the dependency hold waits on its PR merging; a reap revert would
        # re-park it. With an id it holds no lane slot, so class 13 never reports
        # it. Without an id it is a settled park and holds none either, unless a
        # live worker or unsettled claim keeps it occupying (#3774); only then
        # does class 13 report it.
        DEPENDENCY_HOLD_DISPOSITION,
        DispatchSkipReason.ATTEMPT_CAP_BLOCKED.value,
        ADOPTED_HEAD_DRIFT_DISPOSITION,
        LEGACY_ADOPT_PR_NOT_GREEN_DISPOSITION,
        ADOPT_PR_STATE_UNKNOWN_DISPOSITION,
        REVIEW_APPROVAL_GATE_DISPOSITION,
        # #3790: the claim-time capability park. Clears only by fixing config
        # and requeuing, so a reap revert would re-park it into the same refusal.
        REVIEW_CAPABILITY_UNMET_DISPOSITION,
        REVIEW_ENGINE_UNSUPPORTED_DISPOSITION,
        # #4445: waits on the operator fixing the setup command or environment;
        # a reap revert would run the same failing setup again.
        WORKTREE_SETUP_FAILED_DISPOSITION,
        # #4600: waits on the operator fixing the cw state directory; a reap
        # revert would re-run a finished plan stage into the same failed write.
        PLAN_COPY_WRITE_FAILED_DISPOSITION,
        # #4420: an operator stop waits on `cw dev-queue approve`, and an
        # unenforceable one on a config fix; a reap revert would only re-run a
        # finished stage, or re-park the row into the same refusal.
        STAGE_STOP_HELD_DISPOSITION,
        STAGE_STOP_UNENFORCEABLE_DISPOSITION,
        # RFC 0019 H2b (#3744): the binding reachability parks. The reader
        # canonicalizes first, so a persisted legacy tracker_mcp_gate row
        # (TRACKER_MCP_GATE_DISPOSITION, read as binding_unreachable) stays
        # gated without being listed here.
        BINDING_UNBOUND_DISPOSITION,
        BINDING_UNREACHABLE_DISPOSITION,
        BINDING_TOOL_MISSING_DISPOSITION,
        GATE_TIMEOUT_DISPOSITION,
        GATE_NOT_RUN_DISPOSITION,
        AWAITING_CI_EVIDENCE_DISPOSITION,
    }
)

# Prefix shared by every codex fix-loop breach reason stamped onto
# ``TicketTask.blocked_reason`` (``cw.codex_review._const.CODEX_FIX_*``, e.g.
# codex_fix_scope_drift, codex_fix_growth_budget_exceeded). Those rows carry
# disposition ``blocked``, so only the reason identifies them. They wait on an
# operator reading the breach; a reap revert re-dispatches a ticket that
# already has a PR and re-runs the fix loop into the same breach (#2730). A
# prefix, not an enumeration, so a new breach reason is covered automatically.
_CODEX_FIX_BLOCKED_REASON_PREFIX = "codex_fix_"

# ``blocked_reason`` a worker stamps when the auto-mode classifier denies a tool
# call (the Tool-Use Denial Exit). Mirrors the KNOWN_BLOCKER_REASONS literal;
# tests/test_doctor_tool_denied_park.py pins the two together. It selects the
# provenance recipe for a dead-session row (#2617); the finding class and the
# reap selection do not depend on it.
_TOOL_DENIED_BLOCKER_REASON = "tool_denied"

# Wedge class for ACTIVE/IDLE sessions with no matching daemon entry (crash/SSH
# failure path that leaves roster absent but session still "active" in cw state).
_WEDGE_ACTIVE_NO_DAEMON_ENTRY = "wedge/active-no-daemon-entry"

# Wedge class for ACTIVE DAEMON sessions still present ("idle") in the daemon
# roster with a stale transcript and no terminal sentinel (#2078). Mirror of
# _WEDGE_ACTIVE_NO_DAEMON_ENTRY for the opposite roster shape: that class
# fires when the daemon entry is ABSENT (crash/SSH failure); this one fires
# when the entry is PRESENT but the harness never signaled completion (the
# stop_hook/command.py background_tasks permanent-defer race) -- see
# _check_wedge_active_daemon_stale_no_sentinel's docstring for the mechanism.
_WEDGE_ACTIVE_DAEMON_STALE_NO_SENTINEL = "wedge/active-daemon-stale-no-sentinel"

# Wedge class for ACTIVE/IDLE DAEMON sessions carrying NEITHER liveness channel
# -- no daemon surface_ref and no local_liveness handle -- past their spawn
# grace (#2237). compute_drift skips a null surface_ref (load-bearing for the
# local/opencode executors, whose local_liveness reconcile/local.py owns), so
# class-6 never sees such a row, yet dispatch's running_count still counts it
# against the client ceiling. Advisory only (ADR-0014): the eligibility test is
# absence plus elapsed time, with no roster, PID, or terminal-result evidence,
# so --reap never mutates it; the recipe names `cw spawn close <id>` instead.
# For opencode sessions it names stopping the process first (#2663):
# `cw spawn close` alone does not stop a fire-and-forget worker.
_WEDGE_ACTIVE_NULL_LIVENESS_ORPHAN = "wedge/active-null-liveness-orphan"

# Wedge class for daemon roster workers whose surface_ref names a cw session
# already TERMINAL, or no cw session at all and evidenced orphaned (#2480,
# #2670). Distinct from every
# class above: those key off a queue task or cw Session; this one keys off a
# live *roster* entry that has outlived its (or never had a) owning session
# -- the leak that makes cw.worktree.live_home_reason report a finished
# ticket's worktree occupied forever. See cw.reconcile.leaked_workers for the
# shared detection/stop authority this check and its --reap remedy both use.
_WEDGE_LEAKED_DAEMON_WORKER = "wedge/leaked-daemon-worker"

# Wedge class (13) for BLOCKED_ON_USER rows parked on a deliberate operator gate
# (``_is_operator_gated_park``) that still hold a lane slot (#2739), that is,
# whose worker is live or whose claim is unsettled (#3774). The visible
# counterpart of the class-5 exclusion above: class 5 skips these rows because
# they only look dead, so without this class an operator sees a lane slot held
# by a row no doctor finding names. Advisory only: it must stay out of every
# ``--reap`` selector (``_reap_wedge_findings`` lists it in
# ``_RUNNING_EXCLUDED_CLASSES``), and its recipe is the row's own
# ``cw dev-queue`` next command, never ``cw doctor --reap``.
_WEDGE_OPERATOR_GATED_PARK = "wedge/operator-gated-park"
