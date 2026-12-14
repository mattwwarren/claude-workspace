"""Reason and key constants for the ``cw.cli.stop_hook`` package.

The ``sentinel_unroutable`` page reason, the ``session.last_result`` keys the
staged-emit route merges in, the #4034 :class:`StopEarlyReturn` reasons, and
:data:`_LOGGER_NAME`, the pinned logger name
every submodule of this package logs under. Imports nothing from its
siblings: the root of the package's layering. Split out of the flat
``cli/stop_hook.py`` (#2496).
"""

from __future__ import annotations

from enum import StrEnum

# Pinned logger name for every record this package emits. Deliberately a
# literal, not ``__name__``: the pre-split ``cli/stop_hook.py`` logged under
# this fixed name, and anything filtering/configuring logging by exact logger
# name must keep seeing it after the package split (#2496).
_LOGGER_NAME = "cw.cli.stop_hook"

# ``paused_status`` of the signal-only ``session.needs_attention`` page fired
# when a staged emit_cli result reaches the resolution step and neither its
# reconstruction nor the transcript fallback yields a routable sentinel
# (#2458). See docs/session-disposition.md §6d.
_SENTINEL_UNROUTABLE_REASON = "sentinel_unroutable"

# Merged-in (never overwriting) companions to reconcile._shared's own
# _SENTINEL_PARTIAL_ROUTE_CONSUMED_KEY, stamped onto session.last_result
# alongside it in the same complete_session=False accepted-route branch
# (#2458 fix cycle 5, Action 2). The already_routed short-circuit skips
# _apply_sentinel_to_task entirely on the completing call, which otherwise
# leaves rescued/task_already_terminal at their init-False defaults even
# when the first (partial-route) call's outcome was rescued=True (a #918
# late-parked-task rescue) -- silently dropping that fact from the eventual
# SESSION_COMPLETED payload. Local to this package (not reconcile/_shared/,
# out of this cycle's approved scope): only this function reads or writes
# them.
_STAGED_ROUTE_RESCUED_KEY = "sentinel_partial_route_rescued"
_STAGED_ROUTE_TASK_ALREADY_TERMINAL_KEY = "sentinel_partial_route_task_already_terminal"
# Merged-in (never overwriting) flag stamped onto session.last_result the
# first time the no-sentinel/not-parked bail below is found genuinely
# pageable (#2458 fix cycle 6). Deliberately NOT
# reconcile._shared._SENTINEL_PARTIAL_ROUTE_CONSUMED_KEY: that flag means
# "actually routed" and is read by holds_staged_emit_result, the shared
# candidacy predicate for the idle sweep and cw spawn close's retry path --
# setting it here (a route that never succeeded) would wrongly tell those
# two call sites the result had been routed and block them from ever
# retrying it. This flag only dedups the WARNING + SESSION_NEEDS_ATTENTION
# sentinel_unroutable page across repeat Stops that land on the same
# still-unroutable bail; it is local to this package and read only by
# _sentinel_unroutable, never by holds_staged_emit_result.
_SENTINEL_UNROUTABLE_PAGED_KEY = "sentinel_unroutable_paged"

# Stop-hook auto-continuation (GitHub #2348, R1): the most times one stage's
# row is sent the nudge below for a turn that ended in text with no sentinel.
# The counter lives on the dev-queue row (``TicketTask.stop_continuations``) so
# it spans sessions and resets only on a real stage change. After the cap the
# hook falls through to today's behaviour unchanged.
MAX_STOP_CONTINUATIONS = 2

# The fixed continuation message, sent as the Stop hook's ``reason``. Named
# and fixed on purpose (R1: no injected system prompt, no open-item listing),
# so the hook reads no tracker and no network.
STOP_CONTINUATION_NUDGE = (
    "Your stage is not finished. Either finish the stage and emit the "
    "AUTO_DEV_RESULT sentinel, or, if something is blocking you, emit a "
    "blocked sentinel stating the reason."
)


class StopEarlyReturn(StrEnum):
    """Every reason ``cw signal-stop`` returns without completing (#4034).

    The value is the ``reason`` of a ``session.stop_hook_early_return`` event
    and of its pinned-logger line. Each reason's log level and whether it is
    persisted live in ``early_return``. The first five are identity-less:
    they fire before a cw session id is known, so they are log-only.
    """

    STDIN_UNREADABLE = "stdin_unreadable"
    CWD_MISSING = "cwd_missing"
    CONTEXT_MISSING = "context_missing"
    CONTEXT_UNREADABLE = "context_unreadable"
    CONTEXT_SESSION_ID_INVALID = "context_session_id_invalid"
    BACKGROUND_TASKS_PENDING = "background_tasks_pending"
    SESSION_NOT_FOUND = "session_not_found"
    SESSION_SETTLED = "session_settled"
    STALE_CLAUDE_SESSION = "stale_claude_session"
    USER_ORIGIN = "user_origin"
    ROUTED_BACKGROUND_TASKS_PENDING = "routed_background_tasks_pending"
    LANDED_TERMINAL = "landed_terminal"
    PARKED_ABANDONED = "parked_abandoned"
    STAGE_MISMATCH_REFUSED = "stage_mismatch_refused"
    SENTINEL_UNROUTABLE = "sentinel_unroutable"
    NO_SENTINEL_DEFERRED = "no_sentinel_deferred"
    GATE_JOB_RUNNING = "gate_job_running"
