"""Which cw session a harness process speaks for, checked fail closed (#4606).

A stage session's MCP server learns cw's ``Session.id`` from the worktree's
``.claude/cw-context.json``. That file alone is not enough: any ``claude``
process started in the same worktree (a clean-mode reviewer, say) reads the
same file. So the harness's own session id must agree with the row as well.

The two id spaces meet on the row: ``claude_session_id`` is the harness's full
UUID, recorded at spawn or by a later reconcile pass, and ``surface_ref`` is
that UUID's leading characters. Only equality with the recorded UUID is a
positive match; the prefix is enough to read, never to acknowledge.

This is not authentication. The environment and the files are open to any
local process (ADR-0017, #4606 amendment).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.exceptions import SessionCallerError

if TYPE_CHECKING:
    from cw.models import CwState, Session

NO_CW_CONTEXT = "no_cw_context"
UNKNOWN_SESSION = "unknown_session"
NO_HARNESS_ID = "no_harness_id"
SESSION_MISMATCH = "session_mismatch"
IDENTITY_UNCONFIRMED = "identity_unconfirmed"

_DETAILS = {
    NO_CW_CONTEXT: "No cw session context was found for this directory.",
    UNKNOWN_SESSION: "cw has no session with the id in this directory's context.",
    NO_HARNESS_ID: "The harness passed no CLAUDE_CODE_SESSION_ID to this server.",
    SESSION_MISMATCH: (
        "This harness session is not the one cw records for this directory."
    ),
    IDENTITY_UNCONFIRMED: (
        "cw has not recorded this session's Claude session id yet; the messages "
        "stay queued. Retry later."
    ),
}


def _refusal(code: str) -> SessionCallerError:
    return SessionCallerError(code, _DETAILS[code])


def _check_harness_id(
    session: Session, harness_session_id: str, *, require_recorded_id: bool
) -> None:
    """Raise unless *harness_session_id* may act as *session* at this level."""
    recorded = session.claude_session_id
    if recorded is not None:
        if recorded != harness_session_id:
            raise _refusal(SESSION_MISMATCH)
        return
    if not session.surface_ref or not harness_session_id.startswith(
        session.surface_ref
    ):
        raise _refusal(SESSION_MISMATCH)
    if require_recorded_id:
        raise _refusal(IDENTITY_UNCONFIRMED)


def resolve_caller(
    state: CwState,
    *,
    context_session_id: str | None,
    harness_session_id: str | None,
    require_recorded_id: bool,
) -> Session:
    """Return the session row the calling harness process may act for.

    *require_recorded_id* is the acknowledge level: it accepts only equality
    with the row's recorded ``claude_session_id``. The read level also accepts
    a row with no recorded id whose ``surface_ref`` prefixes the harness id.

    Raises :class:`~cw.exceptions.SessionCallerError` in every other case.
    """
    if not context_session_id:
        raise _refusal(NO_CW_CONTEXT)
    # Exact id only: find_by_name_or_id also matches session names.
    session = next((s for s in state.sessions if s.id == context_session_id), None)
    if session is None:
        raise _refusal(UNKNOWN_SESSION)
    if not harness_session_id:
        raise _refusal(NO_HARNESS_ID)
    _check_harness_id(
        session, harness_session_id, require_recorded_id=require_recorded_id
    )
    return session
