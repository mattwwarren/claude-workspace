"""Complete a fix session whose turn the harness reports finished (#4034).

A fix session is spawned ``headless=False`` with ``purpose=FIX`` and emits no
sentinel, so the idle router never routes it and only its own Stop hook
completes it. When that Stop hook returns early (for instance at the
``background_tasks`` deferral, whose "another Stop will fire" is not
guaranteed, #1889), the fix session stays ACTIVE and its review row stays
RUNNING with ``fix_dispatch_session_id`` set, stranded until an operator
closes it. This sweep is the backstop.

Trigger is evidence (ADR-0014 ``Clarification (#4034)``): the harness's own
roster entry says ``state == "done"`` (the shape of the operator's real
capture, R1; ``status`` is never read) with no truthy ``waitingFor``, for a
live FIX-purpose DAEMON session that a RUNNING row names in
``fix_dispatch_session_id``. Two settle delays sit on top and never act
alone: no ``agent_spawn_stamp`` still draining, and a transcript quiet for
``sentinel_unrouted_check_seconds``. Every unevidenced case fails closed: no
roster entry, a missing ``state`` or ``sessionId``, an unknown transcript
age, or a session newer than the roster capture.

The act: a ``session.completed`` (``reason: "fix_turn_ended"``) recorded first,
then COMPLETED/NORMAL and one ``save_state``, with the surface stop queued on
*deferred* (it runs after ``sessions_lock`` releases, #1232). A named emit
failure is logged by type and the session still completes. Any other emit
exception propagates before any session's status is changed or saved, so the
in-memory state is untouched; each session's stop is queued inside the emit,
so stops already queued for earlier sessions still run (``reconcile()`` drains
the deferred jobs from a ``finally``), and the affected session stays ACTIVE
for the next tick to re-find. The sweep writes no queue row; the existing
``_act_on_fix_dispatch_completions`` unparks the row on the same tick. The
event completes no row in the dispatch consumer, which matches rows by
``session_id`` (the review session's id). Not gated by ``reap_policy``
(ADR-0006 amendment #4034); never stops a surface inline, never touches a
worktree.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from pydantic import ValidationError

from cw.config import save_state
from cw.events import record_event
from cw.models import (
    CompletionReason,
    OrchestratorEventType,
    QueueItemStatus,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
)
from cw.reconcile._shared import (
    _LIVE_STATUSES,
    _transcript_age_seconds,
)
from cw.reconcile._shared._roster import (
    fix_dispatch_row_for_session,
    session_may_postdate_roster,
)
from cw.reconcile.deferred import defer_surface_stop
from cw.reconcile.idle._detect import _background_work_still_draining

if TYPE_CHECKING:
    from datetime import datetime

    from cw.models import CwState, OrchestratorConfig, Session, TicketTask
    from cw.reconcile.deferred import DeferredReconcileJobs

_log = logging.getLogger(__name__)

FIX_TURN_ENDED_REASON = "fix_turn_ended"
_HARNESS_DONE_STATE = "done"
# What ``record_event`` can raise for a SESSION_COMPLETED payload: OSError from
# the inbox lock and append (locks raise TimeoutError, an OSError subclass),
# ValueError and its pydantic subclass ValidationError from building the event.
_EMIT_FAILURES = (OSError, ValueError, ValidationError)


def _candidate_row(
    session: Session,
    tasks: list[TicketTask],
    roster_captured_at: datetime | None,
) -> TicketTask | None:
    """The RUNNING row this live FIX DAEMON worker session is the fix dispatch of."""
    if not (
        session.origin is SessionOrigin.DAEMON
        and session.purpose is SessionPurpose.FIX
        and session.status in _LIVE_STATUSES
        and not session.is_orchestrator
        and not session_may_postdate_roster(session, roster_captured_at)
    ):
        return None
    # The eligibility predicate above runs first, so this task scan happens only
    # for the few live DAEMON fix sessions, never once per session in state.
    row = fix_dispatch_row_for_session(session, tasks)
    if row is None or row.status is not QueueItemStatus.RUNNING:
        return None
    return row


def _harness_reports_done(entry: dict[str, object] | None) -> bool:
    """Roster ``state == "done"`` and nothing awaited; a missing key is no evidence."""
    return (
        entry is not None
        and entry.get("state") == _HARNESS_DONE_STATE
        and not entry.get("waitingFor")
    )


def _settled(session: Session, *, now: datetime, config: OrchestratorConfig) -> bool:
    """The settle delays: no background work draining, transcript quiet long enough."""
    if _background_work_still_draining(session, now=now, config=config):
        return False
    age = _transcript_age_seconds(session, now)
    if age is None:
        _log.debug("finished fix session %s spared: transcript age unknown", session.id)
        return False
    return age >= config.sentinel_unrouted_check_seconds


def _emit_completion(
    session: Session,
    row: TicketTask,
    surface_ref: str,
    *,
    deferred: DeferredReconcileJobs,
) -> None:
    """Record ``session.completed`` and queue the surface stop.

    The named failures (``_EMIT_FAILURES``) are logged by type name only and the
    session still completes: the completion is recorded as lost, not the
    session. Any other exception propagates before *this* session's stop is
    queued; stops queued by earlier sessions in the same sweep stay queued.
    """
    try:
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "session_id": session.id,
                "session_name": session.name,
                "client": session.client,
                "ticket_id": row.ticket_id,
                "claude_session_id": session.claude_session_id,
                "crashed": False,
                "reason": FIX_TURN_ENDED_REASON,
            },
        )
    except _EMIT_FAILURES as exc:
        _log.warning(
            "session.completed for finished fix session %s not recorded: %s",
            session.id,
            type(exc).__name__,
        )
    defer_surface_stop(deferred, surface_ref)


def sweep_finished_fix_sessions(
    state: CwState,
    *,
    agents: list[dict[str, object]],
    surface_to_full: dict[str, str],
    tasks: list[TicketTask],
    now: datetime,
    config: OrchestratorConfig,
    deferred: DeferredReconcileJobs,
    roster_captured_at: datetime | None = None,
) -> list[str]:
    """Complete every finished fix session; return the session ids completed.

    *agents* is the tick's unfiltered roster snapshot and *surface_to_full*
    ``normalize_roster``'s map of it. Saves state once, only when a session
    completed, then records the events and queues the stops.
    """
    by_session_id = {
        sid: a for a in agents if isinstance(sid := a.get("sessionId"), str)
    }
    completed: list[tuple[Session, TicketTask, str]] = []
    for session in state.sessions:
        surface_ref = session.surface_ref
        if not surface_ref:
            continue
        row = _candidate_row(session, tasks, roster_captured_at)
        if row is None:
            continue
        entry = by_session_id.get(surface_to_full.get(surface_ref, ""))
        if not _harness_reports_done(entry):
            continue
        if not _settled(session, now=now, config=config):
            continue
        completed.append((session, row, surface_ref))
    if not completed:
        return []
    # Audit before persist (#4034 MUST_FIX): a crash after save_state but before
    # the event would leave a completion with no record. The reverse crash leaves
    # the session live, and the next tick re-finds and re-audits it. Status is
    # set only after every emit, so an unnamed emit failure propagates with the
    # in-memory state untouched and no later save can persist an unaudited
    # COMPLETED. Each stop is queued inside its emit, ahead of the status loop
    # and save_state: stops already queued for earlier sessions still run if a
    # later emit raises (reconcile() drains the deferred jobs from a finally),
    # and every queued stop runs if save_state raises. The affected session
    # stays ACTIVE in sessions.json; the next tick re-finds it.
    for session, row, surface_ref in completed:
        _emit_completion(session, row, surface_ref, deferred=deferred)
    for session, _row, _ref in completed:
        session.status = SessionStatus.COMPLETED
        session.completed_at = now
        session.completed_reason = CompletionReason.NORMAL
    save_state(state)
    return [session.id for session, _row, _ref in completed]
