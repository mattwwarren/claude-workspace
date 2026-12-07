"""The one ``SessionView`` builder shared by ``cw dev-queue show`` (#4034).

``ticket_view`` renders a row's own session and ``ticket_view_fix`` renders the
row's fix session; both must read the same fields the same way. The builder
lives in this module, below both, because ``ticket_view`` imports
``ticket_view_fix`` and a shared helper in either would be a cycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.models.ticket_view import SessionView
from cw.reconcile._shared import session_daemon_liveness

if TYPE_CHECKING:
    from cw.models import Session
    from cw.ticket_view import ViewSources


def build_session_view(
    session_id: str,
    session: Session | None,
    sources: ViewSources,
    *,
    attention_state: str | None,
) -> SessionView:
    """The view of *session* (or of an unresolved *session_id* when ``None``).

    The roster is read through ``sources.roster_ids`` only when a session
    resolved; an unreadable roster yields ``in_roster=None``. *attention_state*
    is the caller's own scoring and is ignored when the session is unresolved.
    """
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
        attention_state=attention_state,
    )
