"""Signal-only page for a worker blocked on a permission prompt (#3957).

A background worker whose tool call needs approval sits in the roster as
``status: waiting`` with ``waitingFor: permission prompt``. Nothing answers
that prompt, so the row looks running while the worker is dead in the water,
and the liveness page only fires at its top staleness bucket. This sweep reads
the roster the tick already holds and pages the operator the first time it
sees such a wait, once per distinct request.

It never approves, stops, parks, requeues or times out a session (ADR-0014).
The only state it writes is the page latch ``Session.permission_wait_paged_needs``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.config import save_state
from cw.events import record_event
from cw.models import (
    TERMINAL_SESSION_STATUSES,
    OrchestratorEventType,
    SessionOrigin,
    SessionPurpose,
)
from cw.native_daemon import read_supervisor_needs
from cw.reconcile import _deps
from cw.reconcile._shared import _redact_and_truncate, ticket_id_for_session

if TYPE_CHECKING:
    from datetime import datetime

    from cw.models import CwState, Session, TicketTask

_log = logging.getLogger(__name__)

PERMISSION_PROMPT_BLOCKED_REASON = "permission_prompt_blocked"
_WAITING_STATUS = "waiting"
_PERMISSION_PROMPT_WAIT = "permission prompt"
_UNREPORTED_REQUEST = "unreported request"


def _roster_by_short_id(
    agents: list[dict[str, object]],
) -> dict[str, dict[str, object]]:
    """Index roster entries by the 8-char short id cw stores as ``surface_ref``."""
    indexed: dict[str, dict[str, object]] = {}
    for agent in agents:
        sid = agent.get("sessionId")
        if isinstance(sid, str):
            indexed[sid[:8]] = agent
    return indexed


def _is_permission_wait(entry: dict[str, object]) -> bool:
    """Tool-agnostic predicate: waiting on a permission prompt, nothing else."""
    return (
        entry.get("status") == _WAITING_STATUS
        and entry.get("waitingFor") == _PERMISSION_PROMPT_WAIT
    )


def _is_candidate(session: Session) -> bool:
    """DAEMON-origin, live, worker-role sessions with a surface to inspect."""
    return (
        session.origin == SessionOrigin.DAEMON
        and session.status not in TERMINAL_SESSION_STATUSES
        and bool(session.surface_ref)
        and not session.is_orchestrator
        and session.purpose != SessionPurpose.ORCHESTRATE
    )


def _row_for(session: Session, tasks: list[TicketTask]) -> TicketTask | None:
    """The queue row this session works for, joined by client and either id."""
    for task in tasks:
        if task.client != session.client:
            continue
        if session.id in (task.session_id, task.fix_dispatch_session_id):
            return task
    return None


def _request_name(surface_ref: str) -> tuple[str, bool]:
    """Return ``(redacted request, readable)`` for a waiting session."""
    needs = read_supervisor_needs(surface_ref)
    if needs is None:
        return _UNREPORTED_REQUEST, False
    return _redact_and_truncate(needs), True


def _next_latch(latch: str | None, name: str, readable: bool) -> str | None:
    """Return the latch to store when a page should fire, else None.

    A readable request pages when it differs from the latch. An unreadable one
    pages only when nothing has paged yet, storing the placeholder so later
    unreadable reads stay silent; it never overwrites a named page.
    """
    if readable:
        return name if name != latch else None
    return _UNREPORTED_REQUEST if latch is None else None


def _breadcrumbs(name: str, session: Session) -> str:
    return (
        f"Permission request: {name}. Nothing was approved and the session was "
        f"left running. Inspect: claude attach {session.surface_ref}. "
        f"Close if abandoned: cw spawn close {session.id}."
    )


def _page_payload(
    session: Session,
    row: TicketTask | None,
    *,
    name: str,
    now: datetime,
) -> dict[str, object]:
    ticket_id = (
        row.ticket_id if row is not None else ticket_id_for_session(session.name)
    )
    payload: dict[str, object] = {
        "session_id": session.id,
        "session_name": session.name,
        "client": session.client,
        "ticket_id": ticket_id,
        "claude_session_id": session.claude_session_id,
        "paused_status": PERMISSION_PROMPT_BLOCKED_REASON,
        "breadcrumbs": _breadcrumbs(name, session),
        "crashed": False,
        "lane": row.lane if row is not None else session.lane,
        "renotify_marker": now.isoformat(),
    }
    if row is not None:
        payload["stage"] = row.stage.value
    return payload


def _emit_page(
    session: Session, row: TicketTask | None, *, name: str, now: datetime
) -> bool:
    """Record the page event and push once. False when the write failed (retry)."""
    payload = _page_payload(session, row, name=name, now=now)
    correlation_id = str(payload["ticket_id"] or session.id)
    try:
        record_event(
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            payload,
            correlation_id=correlation_id,
        )
    except OSError:
        _log.warning(
            "permission-wait page for session %s not written; retrying next tick",
            session.id,
            exc_info=True,
        )
        return False
    _deps.fire_push_notification(session.name, session.client)
    return True


def _sweep_one(
    session: Session,
    *,
    roster: dict[str, dict[str, object]],
    tasks: list[TicketTask],
    now: datetime,
) -> tuple[bool, bool]:
    """Handle one candidate. Returns ``(paged, latch_changed)``."""
    surface_ref = session.surface_ref or ""
    entry = roster.get(surface_ref)
    if entry is None:
        return False, False
    if not _is_permission_wait(entry):
        changed = session.permission_wait_paged_needs is not None
        session.permission_wait_paged_needs = None
        return False, changed
    name, readable = _request_name(surface_ref)
    latch = _next_latch(session.permission_wait_paged_needs, name, readable)
    if latch is None:
        return False, False
    row = _row_for(session, tasks)
    if not _emit_page(session, row, name=name, now=now):
        return False, False
    session.permission_wait_paged_needs = latch
    return True, True


def sweep_permission_waiting_sessions(
    state: CwState,
    *,
    agents: list[dict[str, object]],
    native_live: set[str],
    tasks: list[TicketTask],
    now: datetime,
) -> list[str]:
    """Page each newly blocked permission wait once; return the session ids paged.

    *agents* is the tick's unfiltered roster snapshot, so ``status`` and
    ``waitingFor`` are present. A session absent from the roster keeps its
    latch; one present but not in a permission wait clears it, so a later
    block pages again. Saves state only when a latch changed.
    """
    roster = _roster_by_short_id(agents)
    paged: list[str] = []
    changed = False
    for session in state.sessions:
        if not _is_candidate(session):
            continue
        if session.surface_ref not in native_live:
            continue
        did_page, did_change = _sweep_one(session, roster=roster, tasks=tasks, now=now)
        changed = changed or did_change
        if did_page:
            paged.append(session.id)
    if changed:
        save_state(state)
    return paged
