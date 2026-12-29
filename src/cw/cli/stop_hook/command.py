"""The ``cw signal-stop`` click command and its post-lock actions.

:func:`signal_stop` is the Stop hook's entrypoint (``@main.command(name=
"signal-stop")``): it handles the ``background_tasks`` deferral and the
``agent_spawn_stamp`` writes, delegates the ``sessions_lock`` window to
``locked._resolve_stop_under_lock``, and then -- after the lock releases --
looks up reported comment ids (#4598), records ticket submissions the session
left (#4599), emits ``SESSION_COMPLETED``, pages
``sentinel_unroutable`` and stops the native daemon worker. Both
``get_native_daemon_client().stop(...)`` calls live here, outside the lock.
Every early return is recorded through ``early_return`` (#4034). Imports
``_constants``, ``payload``, ``agent_stamp``, ``staged_emit``,
``early_return``, ``gate_wait``, ``idle_teammates`` and ``locked``; never
``sessions_lock`` or ``load_state``.
Split out of the flat ``cli/stop_hook.py`` (#2496).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw._hook_context import _write_cw_context_locked
from cw.cli._base import handle_errors, main
from cw.cli._hook_io import _context_str
from cw.cli.stop_hook._constants import (
    _LOGGER_NAME,
    _SENTINEL_UNROUTABLE_REASON,
    StopEarlyReturn,
)
from cw.cli.stop_hook.agent_stamp import (
    _agent_spawn_stamp_is_clear,
    _clear_agent_spawn_stamp,
    _snapshot_agent_spawn_stamp,
    _summarize_background_tasks,
)
from cw.cli.stop_hook.continuation import maybe_continue_headless_turn
from cw.cli.stop_hook.early_return import (
    StopIdentity,
    build_stop_identity,
    record_stop_early_return,
)
from cw.cli.stop_hook.gate_wait import block_for_live_gate_job
from cw.cli.stop_hook.idle_teammates import idle_teammates_only
from cw.cli.stop_hook.locked import (
    _is_foreign_hook,
    _peek_session_for_stop,
    _resolve_stop_under_lock,
    _StopSkipped,
)
from cw.cli.stop_hook.payload import _resolve_signal_stop_context
from cw.cli.stop_hook.staged_emit import _peek_staged_emit_result
from cw.dev_queue import load_dev_queue
from cw.events import record_event
from cw.exceptions import CwError
from cw.models import OrchestratorEventType
from cw.native_daemon import get_native_daemon_client
from cw.posted_comments import look_up_pending_claims
from cw.reconcile import holds_staged_emit_result
from cw.spawn_hooks import remove_main_checkout_hook_files
from cw.ticket_snapshot import ingest_for_session

if TYPE_CHECKING:
    from cw.cli.stop_hook.headless import _HeadlessResolution
    from cw.models import Session

logger = logging.getLogger(_LOGGER_NAME)


@main.command(name="signal-stop")
@handle_errors
def signal_stop() -> None:
    """Emit SESSION_COMPLETED on a Stop hook fire.

    Reads the hook JSON from stdin, extracts ``cwd`` (the worktree path),
    reads ``<cwd>/.claude/cw-context.json`` for cw correlation IDs,
    transitions the matching Session to COMPLETED, and posts a
    ``session.completed`` event to the inbox so the dispatch consumer
    can transition the matching TicketTask to COMPLETED.

    Wired in via ``.claude/settings.local.json`` written by spawn into
    each dispatched session's worktree. Bypasses env-var loss under
    ``claude --bg`` (see GitHub issue #133, design in #147).

    Idempotent: a session already COMPLETED is a no-op (re-firing the
    Stop hook on a subsequent turn won't double-record).

    Best-effort: a missing or unreadable context file is a silent no-op
    so hook execution never blocks claude from exiting.

    Defers when the hook payload carries a non-empty ``background_tasks``
    list AND the session holds no staged emit_cli result yet: the Stop hook
    fires at every main-agent turn boundary, and dispatching a
    ``run_in_background: true`` subagent ends the parent's turn while the
    subagent is still running. Completing the session here would orphan the
    subagent. See issue #151.

    A session that already holds a staged ``cw result emit`` result is
    routed immediately, even mid-background-task (#2458): the TASK is routed
    now, while the SESSION's own completion (``SESSION_COMPLETED`` + daemon
    stop) is deferred until ``background_tasks`` drains or the idle-sweep
    backstop acts. The one exception is a BlockedResult that lands the task
    terminal-FAILED, which stops the provably-leaked daemon worker at once.

    A named subagent is an in-process teammate that never leaves
    ``background_tasks``. Once the session's result is staged or routed and
    every remaining entry is a teammate the harness's job state shows finished,
    those entries count as drained, so the session completes on this Stop
    (:mod:`cw.cli.stop_hook.idle_teammates`, #4597).

    Blocks the turn end (the ``block`` decision on stdout) while a gate job
    is live in a headless session's worktree and nothing is staged, whatever
    ``background_tasks`` holds (#4267): a gate job has no time limit and is
    collected only by polling, so the worker must keep waiting on it. The
    ``agent_spawn_stamp`` writes still run first. Recorded as
    ``gate_job_running``; uncapped.

    A Stop fired by a Claude process other than the session's own worker (a
    ``claude -p`` reviewer, or any Claude hook in a worktree a local-executor
    session owns) writes no stamp, is never blocked and completes nothing
    (#4595). Recorded as ``stale_claude_session``.
    """
    resolved_context = _resolve_signal_stop_context()
    if resolved_context is None:
        return
    hook_payload, context, cwd_value, cw_session_id = resolved_context

    bg_tasks = hook_payload.get("background_tasks")
    bg_count = len(bg_tasks) if isinstance(bg_tasks, list) else 0
    identity = build_stop_identity(
        hook_payload, context, cwd_value, cw_session_id, bg_count
    )
    snapshot = _peek_session_for_stop(cw_session_id)
    # #4597: what still holds the session open. *bg_count* stays the raw count
    # for the audit identity and the landed_terminal log.
    blocking_count = (
        0 if idle_teammates_only(hook_payload, context, snapshot) else bg_count
    )
    skip = _pre_resolve_skip(
        hook_payload, context, cwd_value, blocking_count, snapshot=snapshot
    )
    if skip is not None:
        record_stop_early_return(skip, identity, snapshot)
        return

    # #2458: that "another Stop hook will fire" is not guaranteed (#1889:
    # the upstream async-completion wakeup can be dropped), so a result
    # the worker already emitted must not wait on it. Fast path: one
    # lock-free state read; with nothing staged the session is left
    # untouched exactly as before. Backstops if no further Stop ever
    # fires: the idle sweep routes a staged emit_cli result; the phantom
    # sweep handles a daemon that has exited.
    if blocking_count and not _peek_staged_emit_result(context):
        # #4034: the likeliest stranding site, so it is recorded. The
        # lockless snapshot keeps unknown sessions log-only.
        record_stop_early_return(
            StopEarlyReturn.BACKGROUND_TASKS_PENDING, identity, snapshot
        )
        return

    locked = _resolve_stop_under_lock(
        hook_payload,
        context,
        cwd_value=cwd_value,
        cw_session_id=cw_session_id,
        complete_session=not blocking_count,
    )
    if isinstance(locked, _StopSkipped):
        record_stop_early_return(locked.reason, identity, locked.session)
        return
    session, claude_session_id, resolution = locked
    _look_up_claimed_comments(session, context)
    if stopped_ticket := _context_str(context, "ticket_id"):
        # ``sessions_lock`` is released, so a GitHub ticket may be fetched. Also
        # retries what the routing step above could not record (#4599).
        ingest_for_session(session, stopped_ticket, allow_fetch=True)

    if resolution.rescued is None:
        _record_unrouted_early_return(identity, session, resolution)
        _handle_unrouted_stop(session, context, resolution, bg_count)
        if resolution.continuation_candidate and not blocking_count:
            maybe_continue_headless_turn(
                session, context, hook_payload, cwd_value, claude_session_id
            )
        return

    if blocking_count:
        # #2458: the staged result has routed the task; the session stays
        # live (and its daemon running) for the background work still in
        # flight. A later Stop with background_tasks drained completes it.
        # If none ever fires, reconcile completes a session only idle teammates
        # hold (#4597); for any other, its stranded-routed-result sweep pages
        # the operator once (#2524) and the operator closes it (cw doctor
        # --reap or cw spawn close). The idle sweep no longer routes it.
        record_stop_early_return(
            StopEarlyReturn.ROUTED_BACKGROUND_TASKS_PENDING, identity, session
        )
        return

    payload = _build_completed_payload(
        session,
        context,
        claude_session_id,
        hook_payload,
        rescued=resolution.rescued,
        task_already_terminal=resolution.task_already_terminal,
    )
    record_event(OrchestratorEventType.SESSION_COMPLETED, payload)

    # #3967: a session homed on the main checkout (a `cw orchestrate start`
    # binding) must not leave cw's files there once it is complete. Dispatch
    # workers live in their own worktree and never match.
    remove_main_checkout_hook_files(session)

    # Native bg workers stay registered with the Claude daemon as
    # ``idle`` after their turn ends; without an explicit stop they
    # accumulate in roster.json across dispatches (the very failure
    # mode that motivated GitHub issue #150 in the first place). The
    # stop call is best-effort: native_daemon.stop logs and swallows
    # missing-binary / timeout errors rather than failing the hook.
    if session.surface_ref is not None:
        get_native_daemon_client().stop(session.surface_ref)


def _look_up_claimed_comments(session: Session, context: dict[str, object]) -> None:
    """Look up the comment ids this session's result reported (#4598).

    ``sessions_lock`` is released, so ``gh`` may run. Runs whatever the route
    decided: the ids are stored either way. Never fails the hook; the dispatch
    tick retries what is left.
    """
    ticket_id = _context_str(context, "ticket_id")
    if not ticket_id:
        return
    try:
        rows = load_dev_queue().tasks
    except (OSError, ValueError, CwError) as exc:
        # Why INFO: the row lookup under the lock already warned about the queue.
        logger.info("claimed comment lookup: queue unread: %s", type(exc).__name__)
        return
    try:
        look_up_pending_claims(rows, session.client, ticket_id)
    except (OSError, ValueError, CwError) as exc:
        logger.warning(
            "claimed comment lookup skipped at session stop ticket_id=%s error=%s",
            ticket_id,
            type(exc).__name__,
        )


def _pre_resolve_skip(
    hook_payload: dict[str, object],
    context: dict[str, object],
    cwd_value: str,
    blocking_count: int,
    *,
    snapshot: Session | None,
) -> StopEarlyReturn | None:
    """Run the pre-lock effects; return why this Stop ends here, or ``None``.

    In order: the foreign-hook check, the ``agent_spawn_stamp`` write and the
    live-gate-job block. A missing or unreadable session (*snapshot* ``None``)
    is not foreign, so its stamp is still written. *blocking_count* is the
    background work that still holds the session: 0 also when only idle
    teammates remain (#4597), which clears the stamp.
    """
    # #4595: another Claude process (a `claude -p` reviewer, a stale worker)
    # must not touch the owner's stamp or be held on the owner's gate job.
    if snapshot is not None and _is_foreign_hook(
        snapshot, hook_payload.get("session_id")
    ):
        return StopEarlyReturn.STALE_CLAUDE_SESSION

    if blocking_count:
        # Turn boundary with pending background work — leave the session
        # in its current status; another Stop hook will fire when the bg
        # work drains (the contract `claude --bg + run_in_background: true`
        # relies on: the subagent's result arrives as the next main-agent
        # turn, which then ends, firing Stop again with background_tasks
        # empty). Without this guard, dispatching a run_in_background: true
        # subagent causes the parent to be marked COMPLETED and, for
        # DAEMON-origin sessions, killed via `claude stop`, orphaning the
        # in-flight subagent. See issue #151.
        #
        # #1947: snapshot the live background_tasks count into cw-context.json
        # -- this is the replacement for the removed PostToolUse:Agent
        # decrement, which replaying a real async spawn showed balances at
        # launch-return rather than subagent completion. This field, unlike
        # that hook, tracks the harness's own turn-accounting. Fails open
        # silently (missing file, lock contention, malformed context) via
        # _write_cw_context_locked's own contract -- never raises, never
        # blocks the Stop hook's remaining duties.
        #
        # #2688: also persist a structural summary of the entries (key names,
        # value types, allow-listed scalars; never free text). Computed once,
        # here, outside the lambda: a raise inside the mutate function would
        # be swallowed and silently drop the count snapshot too.
        entries = _summarize_background_tasks(hook_payload.get("background_tasks"))
        _write_cw_context_locked(
            cwd_value,
            lambda ctx: _snapshot_agent_spawn_stamp(
                ctx, blocking_count, entries=entries
            ),
        )
    elif not _agent_spawn_stamp_is_clear(context):
        # #1947: nothing in this Stop's background_tasks blocks -- clear any
        # stale agent_spawn_stamp snapshot a prior deferred turn left behind.
        # Fires even when no session in state.sessions matches the context's
        # session id (an unknown session is not foreign); fails open silently,
        # same contract as the snapshot write above.
        #
        # #2229: skipped when the stamp is already the resolved shape -- no
        # lock, no rewrite. Safe because (a) ``last_stamped_at`` is unread at
        # count 0 (``reconcile/_shared/_worktree_evidence.py`` returns early
        # on a zero count), and (b) the decision uses the unlocked read from
        # above, which is linearizable: an ``agent-spawn-pre`` increment
        # landing after that read is equivalent to "this Stop cleared first,
        # then the spawn incremented". The write path re-reads under the lock
        # and must never be handed ``context``.
        _write_cw_context_locked(cwd_value, _clear_agent_spawn_stamp)

    # #4267: a live gate job holds a headless turn open whatever
    # background_tasks holds, after the stamp writes above so they still run.
    # Uncapped: the block lifts when the job ends.
    if block_for_live_gate_job(context, cwd_value):
        return StopEarlyReturn.GATE_JOB_RUNNING
    return None


def _unrouted_reason(
    session: Session, resolution: _HeadlessResolution
) -> StopEarlyReturn:
    """Name a ``rescued is None`` bail for the #4034 audit record.

    Same precedence as :func:`_handle_unrouted_stop`'s own signals: a
    terminal landing, a #1031 route refusal and the #2135 park each have
    their own; an unroutable staged result is paged (or was already); what
    remains is the headless no-sentinel deferral.
    """
    if resolution.landed_terminal:
        return StopEarlyReturn.LANDED_TERMINAL
    if resolution.stage_mismatch_refused:
        return StopEarlyReturn.STAGE_MISMATCH_REFUSED
    if resolution.parked_abandoned:
        return StopEarlyReturn.PARKED_ABANDONED
    if resolution.sentinel_unroutable_already_paged or _sentinel_unroutable(
        session, resolution
    ):
        return StopEarlyReturn.SENTINEL_UNROUTABLE
    return StopEarlyReturn.NO_SENTINEL_DEFERRED


def _record_unrouted_early_return(
    identity: StopIdentity, session: Session, resolution: _HeadlessResolution
) -> None:
    """Record a ``rescued is None`` bail; never raises (#4034)."""
    record_stop_early_return(_unrouted_reason(session, resolution), identity, session)


def _handle_unrouted_stop(
    session: Session,
    context: dict[str, object],
    resolution: _HeadlessResolution,
    bg_count: int,
) -> None:
    """Act on a ``rescued=None`` bail once ``sessions_lock`` has released.

    Pages ``sentinel_unroutable`` when the bail was neither a route refusal
    nor the #2135 park (:func:`_sentinel_unroutable`), then applies the #1273
    daemon stop. Runs identically whether or not ``background_tasks`` was
    pending (#2458): a leaked worker is leaked whatever it is still waiting
    on, and an unroutable staged result deserves a page either way.

    *bg_count* is the hook payload's ``background_tasks`` length at this
    Stop -- carried through only to log alongside the #1273 daemon stop
    (#2458), so a post-incident read can tell "stopped a leaked worker" from
    "stopped a worker with N background tasks still in flight" instead of
    inferring it from the surrounding Stop-hook fires.
    """
    if _sentinel_unroutable(session, resolution):
        # Defense in depth for a third, rarer failure mode: the hook DID run
        # and resolve, but the staged result is genuinely unroutable. It does
        # not by itself catch the dropped-wakeup shape (#1889 -- a session
        # that never fires another Stop at all); the idle-sweep backstop and
        # the background_tasks-routing in signal_stop close that between them.
        _page_sentinel_unroutable(session, context)
    # #1273: a BlockedResult that itself just landed the task
    # terminal-FAILED leaks the DAEMON worker -- stop it even though the
    # session is never marked COMPLETED. A stage-mismatch (#986) refusal
    # leaves landed_terminal False, so a still-legitimate worker is left
    # alone. Done after the lock releases, matching the
    # network-call-outside-lock convention in signal_stop.
    if resolution.landed_terminal and session.surface_ref is not None:
        logger.info(
            "landed_terminal daemon stop: session=%s surface_ref=%s "
            "pending_background_tasks=%d",
            session.id,
            session.surface_ref,
            bg_count,
        )
        get_native_daemon_client().stop(session.surface_ref)


def _sentinel_unroutable(session: Session, resolution: _HeadlessResolution) -> bool:
    """Whether a ``rescued=None`` bail left a staged emit_cli result unrouted.

    True only when the session holds a terminal emit_cli result (so the
    emit-precedence path ran) and the bail was the no-sentinel one without
    the #2135 park -- i.e. that result's reconstruction AND the transcript
    fallback both failed. A route refusal (#1031, which fires
    ``SENTINEL_STAGE_MISMATCH``), a terminal landing (#1273) and the park
    (``stopped_without_sentinel``) each already have their own signal.

    #2458 fix cycle 6: also False once ``sentinel_unroutable_already_paged``
    -- a *different*, still-unroutable Stop landed on this exact bail before
    and already paged it. Without this, every subsequent bg_count==0
    drained-transition Stop for a session stuck in this bail re-pages
    forever, since (unlike the bg_count>0 fast path, which
    ``_peek_staged_emit_result`` short-circuits before resolution even runs)
    nothing else gates a bg_count==0 Stop from reaching this bail's
    resolution step every single time.
    """
    return (
        not resolution.landed_terminal
        and not resolution.parked_abandoned
        and not resolution.stage_mismatch_refused
        and not resolution.sentinel_unroutable_already_paged
        and holds_staged_emit_result(session)
    )


def _page_sentinel_unroutable(session: Session, context: dict[str, object]) -> None:
    """WARNING + signal-only ``session.needs_attention`` (#2458, §6d).

    No task-row mutation: the row stays RUNNING so the idle-sweep backstop or
    a later Stop can still route it. Fired outside ``sessions_lock``, like
    ``SESSION_COMPLETED``.
    """
    ticket_id = _context_str(context, "ticket_id")
    logger.warning(
        "sentinel_unroutable: session=%s ticket=%s last_result_source=%s -- "
        "a staged emit_cli result could not be reconstructed and the "
        "transcript carried no routable sentinel either",
        session.id,
        ticket_id,
        session.last_result_source,
    )
    record_event(
        OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        {
            "session_id": session.id,
            "session_name": session.name,
            "client": session.client,
            "ticket_id": ticket_id,
            "claude_session_id": session.claude_session_id,
            "paused_status": _SENTINEL_UNROUTABLE_REASON,
            "breadcrumbs": (
                "Stop hook fired with an emit_cli result staged but no route "
                "was accepted (emit reconstruction and transcript parse both "
                "failed)"
            ),
            "crashed": False,
            "lane": session.lane,
        },
        correlation_id=ticket_id,
    )


def _build_completed_payload(
    session: Session,
    context: dict[str, object],
    claude_session_id: object,
    hook_payload: dict[str, object],
    *,
    rescued: bool,
    task_already_terminal: bool = False,
) -> dict[str, object]:
    """Build the SESSION_COMPLETED event payload.

    When *rescued* is True (a late Stop-hook sentinel salvaged an idle-parked
    task, #918) the payload carries ``rescued``/``rescue_reason``; those keys
    are omitted otherwise so the common path is unchanged (no new event type).
    When *task_already_terminal* is True (GitHub #1692: a #1189 raced-to-
    terminal lookup miss) the payload carries ``task_already_terminal`` so an
    operator can tell this completion apart from an ordinary one. Extracted
    to keep signal_stop under the branch cap.
    """
    payload: dict[str, object] = {
        "session_id": session.id,
        "session_name": session.name,
        "client": context.get("client"),
        "ticket_id": context.get("ticket_id"),
        "claude_session_id": claude_session_id,
        "hook_event": hook_payload.get("hook_event_name"),
        "crashed": False,
    }
    if rescued:
        payload["rescued"] = True
        payload["rescue_reason"] = "late_sentinel"
    if task_already_terminal:
        payload["task_already_terminal"] = True
    return payload
