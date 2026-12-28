"""The shared act of a sweep that completes a live session on evidence (#4597).

A caller decides which sessions are finished; :func:`complete_on_evidence`
records, mutates, saves and queues the surface stops. Extracted from
``fix_session_finished`` (#4034) so its callers cannot drift apart on the
order, which is what makes a crash or a failed emit recoverable.

It runs under the caller's ``sessions_lock``. It writes no queue row and no
``last_result``, and never stops a surface inline: each stop is queued on the
post-lock sink (#1232).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

from pydantic import ValidationError

from cw.config import save_state
from cw.events import record_event
from cw.models import CompletionReason, OrchestratorEventType, SessionStatus
from cw.reconcile.deferred import defer_surface_stop

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from cw.models import CwState, Session
    from cw.reconcile.deferred import DeferredReconcileJobs

_log = logging.getLogger(__name__)

# What ``record_event`` can raise for a SESSION_COMPLETED payload: OSError from
# the inbox lock and append (locks raise TimeoutError, an OSError subclass),
# ValueError and its pydantic subclass ValidationError from building the event.
_EMIT_FAILURES = (OSError, ValueError, ValidationError)


class EvidencedCompletion(NamedTuple):
    """One session its sweep found finished, with its ticket and surface."""

    session: Session
    ticket_id: str
    surface_ref: str


def _emit_completion(
    completion: EvidencedCompletion, *, reason: str, deferred: DeferredReconcileJobs
) -> None:
    """Record ``session.completed`` and queue the surface stop.

    The named failures (``_EMIT_FAILURES``) are logged by type name only and the
    session still completes: the completion is recorded as lost, not the
    session. Any other exception propagates before *this* session's stop is
    queued; stops queued by earlier sessions in the same sweep stay queued.
    """
    session = completion.session
    try:
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "session_id": session.id,
                "session_name": session.name,
                "client": session.client,
                "ticket_id": completion.ticket_id,
                "claude_session_id": session.claude_session_id,
                "crashed": False,
                "reason": reason,
            },
        )
    except _EMIT_FAILURES as exc:
        _log.warning(
            "session.completed for session %s not recorded: reason=%s error=%s",
            session.id,
            reason,
            type(exc).__name__,
        )
    defer_surface_stop(deferred, completion.surface_ref)


def complete_on_evidence(
    state: CwState,
    completions: Sequence[EvidencedCompletion],
    *,
    reason: str,
    now: datetime,
    deferred: DeferredReconcileJobs,
) -> list[str]:
    """Complete every session in *completions*; return their ids.

    Records each event and queues each stop, then marks the sessions
    COMPLETED/NORMAL and saves *state* once. An empty *completions* returns
    ``[]`` and saves nothing.
    """
    if not completions:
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
    for completion in completions:
        _emit_completion(completion, reason=reason, deferred=deferred)
    for session, _ticket_id, _surface_ref in completions:
        session.status = SessionStatus.COMPLETED
        session.completed_at = now
        session.completed_reason = CompletionReason.NORMAL
    save_state(state)
    return [completion.session.id for completion in completions]
