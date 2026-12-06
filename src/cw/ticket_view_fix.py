"""The review fix loop's view for ``cw dev-queue show`` (#4034).

A RUNNING review row hands its fix work to a separate FIX session through
``pending_fix_dispatch`` then ``fix_dispatch_session_id``. The row's own
``session`` field names the review session, so without this view the fix
session an operator needs to inspect appears nowhere on ``show``. The roster is
read (through ``ViewSources``'s lazy, cached ``roster_ids``) only when a fix
session is bound, so a row with no fix session stays free of that read.
"""

from __future__ import annotations

from datetime import UTC
from typing import TYPE_CHECKING

from cw.models.ticket_view import FixDispatchView, SessionView
from cw.reconcile._shared import session_daemon_liveness

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import CwState, Session
    from cw.models.tasks.ticket_task import TicketTask
    from cw.ticket_view import ViewSources

_ABSENT = "-"


def _fix_session(task: TicketTask, state: CwState) -> Session | None:
    """The cw ``Session`` *task*'s fix session id names, or ``None`` if gone.

    ``fix_dispatch_session_id`` is always a ``Session.id``, so this is an id
    match like ``resolve_session_for_task``: a name lookup could raise on an
    ambiguous name, and a read-only view must never raise.
    """
    return next(
        (s for s in state.sessions if s.id == task.fix_dispatch_session_id), None
    )


def _session_view(
    session_id: str, session: Session | None, sources: ViewSources
) -> SessionView:
    if session is None:
        return SessionView(
            id=session_id,
            status=None,
            liveness_bucket=None,
            in_roster=None,
            attention_state=None,
        )
    roster = sources.roster_ids
    in_roster = (
        None if roster is None else session_daemon_liveness(session, roster).in_roster
    )
    return SessionView(
        id=session.id,
        status=session.status.value,
        liveness_bucket=session.liveness_bucket.value,
        in_roster=in_roster,
        attention_state=None,
    )


def build_fix_dispatch_view(
    task: TicketTask, state: CwState, sources: ViewSources
) -> FixDispatchView | None:
    """The fix-loop view of *task*, or ``None`` with no handoff and no fix session."""
    session_id = task.fix_dispatch_session_id
    pending = task.pending_fix_dispatch
    if session_id is None and pending is None:
        return None
    return FixDispatchView(
        session_id=session_id,
        session=(
            None
            if session_id is None
            else _session_view(session_id, _fix_session(task, state), sources)
        ),
        pending_cycle=None if pending is None else pending.cycle,
        pending_requested_at=None if pending is None else pending.requested_at,
    )


def fix_dispatch_text(
    view: FixDispatchView | None,
    session_text: Callable[[SessionView | None], str],
) -> str:
    """The ``fix_dispatch:`` value; *session_text* is ``show``'s own session format."""
    if view is None:
        return _ABSENT
    if view.session is not None:
        return session_text(view.session)
    if view.pending_requested_at is None or view.pending_cycle is None:
        return _ABSENT
    since = view.pending_requested_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"handoff pending dispatch (cycle {view.pending_cycle}, since {since})"
