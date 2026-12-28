"""Complete a routed session that only idle teammates hold open (#4597).

The Stop hook normally finishes such a session itself
(``cw.cli.stop_hook.idle_teammates``). This sweep is the backstop for what no
Stop reports: a teammate's ``doneAt`` landing after the lead's last Stop, a
teammate's background shell ending with no further Stop, and a shell entry the
harness left open.

Trigger is evidence (ADR-0014 ``Clarification (#4597)``): the result is
already routed, the harness roster reads ``status == "idle"`` with nothing
awaited, and the job state, read now, shows a teammate in flight, an idle
``tempo`` and every agent finished. Shell entries are ignored because they were
seen stale; the roster read busy while a shell really ran. No clock and no
transcript age is consulted. Anything missing spares the session.

It applies only to sessions a teammate strands. Every other routed session
stays page-only (``cw.reconcile.routed_result_sessions``), apart from the
shipped release.

The act is :func:`cw.reconcile.evidenced_completion.complete_on_evidence`. It
runs under the caller's ``sessions_lock``, writes no queue row and no
``last_result``, and is not gated by ``reap_policy`` (ADR-0006 amendment
#4597).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

from cw.native_daemon import _is_native_surface_ref, read_supervisor_fan
from cw.reconcile._shared import ticket_id_for_session
from cw.reconcile._shared._roster import session_may_postdate_roster
from cw.reconcile.evidenced_completion import (
    EvidencedCompletion,
    complete_on_evidence,
)
from cw.reconcile.routed_result_sessions import routed_marker_rejection

if TYPE_CHECKING:
    from datetime import datetime

    from cw.models import CwState, Session
    from cw.native_daemon import SupervisorFan
    from cw.reconcile.deferred import DeferredReconcileJobs

_log = logging.getLogger(__name__)

IDLE_TEAMMATES_REASON = "idle_teammates"
# The roster's ``status`` and the job state's ``tempo`` both read this.
_HARNESS_IDLE = "idle"


class _Idle(NamedTuple):
    completion: EvidencedCompletion
    agent_count: int


def _candidate_surface(
    session: Session, roster_captured_at: datetime | None
) -> str | None:
    """The native short id of a routed session this sweep may act on, else None."""
    ref = session.surface_ref
    if (
        ref is None
        or not _is_native_surface_ref(ref)
        or routed_marker_rejection(session) is not None
        # The marker filter covers the orchestrate purpose, not a session
        # registered as an orchestrator under another one.
        or session.is_orchestrator
        or session.local_liveness is not None
        or session_may_postdate_roster(session, roster_captured_at)
    ):
        return None
    return ref


def _harness_reports_idle(entry: dict[str, object] | None) -> bool:
    """Roster ``status == "idle"`` and nothing awaited; a missing key is no evidence."""
    return (
        entry is not None
        and entry.get("status") == _HARNESS_IDLE
        and not entry.get("waitingFor")
    )


def _spare_reason(fan: SupervisorFan) -> str | None:
    """Why *fan* does not show finished teammates and nothing else, or None."""
    checks = (
        (not fan.teammate_in_flight, "no_teammate"),
        (fan.tempo != _HARNESS_IDLE, "tempo_not_idle"),
        (not fan.agents, "no_agent_entry"),
        (not all(fan.agents.values()), "agent_busy"),
    )
    return next((reason for failed, reason in checks if failed), None)


def _idle_session(session: Session, surface_ref: str) -> _Idle | None:
    """The completion for *session* when its job state allows it, else None."""
    fan = read_supervisor_fan(surface_ref)
    ticket_id = ticket_id_for_session(session.name)
    reason = "job_state_unavailable" if fan is None else _spare_reason(fan)
    if reason is None and ticket_id is None:
        reason = "no_ticket_id"
    if fan is None or ticket_id is None or reason is not None:
        _log.debug(
            "idle_teammate_completion spared: session=%s reason=%s", session.id, reason
        )
        return None
    return _Idle(EvidencedCompletion(session, ticket_id, surface_ref), len(fan.agents))


def sweep_idle_teammate_sessions(
    state: CwState,
    *,
    agents: list[dict[str, object]],
    surface_to_full: dict[str, str],
    now: datetime,
    deferred: DeferredReconcileJobs,
    roster_captured_at: datetime | None = None,
) -> list[str]:
    """Complete every routed session only idle teammates hold; return their ids.

    *agents* is the tick's unfiltered roster snapshot and *surface_to_full*
    ``normalize_roster``'s map of it. The job state is read only for a session
    that passes every session and roster check.
    """
    by_session_id = {
        sid: a for a in agents if isinstance(sid := a.get("sessionId"), str)
    }
    found: list[_Idle] = []
    for session in state.sessions:
        surface_ref = _candidate_surface(session, roster_captured_at)
        if surface_ref is None:
            continue
        entry = by_session_id.get(surface_to_full.get(surface_ref, ""))
        if not _harness_reports_idle(entry):
            continue
        idle = _idle_session(session, surface_ref)
        if idle is not None:
            found.append(idle)
    completed = complete_on_evidence(
        state,
        [idle.completion for idle in found],
        reason=IDLE_TEAMMATES_REASON,
        now=now,
        deferred=deferred,
    )
    for (session, ticket_id, surface_ref), agent_count in found:
        _log.info(
            "idle_teammate_completion: session=%s surface_ref=%s ticket=%s "
            "agents=%d roster_status=%s tempo=%s",
            session.id,
            surface_ref,
            ticket_id,
            agent_count,
            _HARNESS_IDLE,
            _HARNESS_IDLE,
        )
    return completed
