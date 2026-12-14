"""The audit trail for ``cw signal-stop``'s early returns (#4034).

Before #4034 every early return of the Stop hook was silent, or at most a
WARNING on the hook's stderr, so a fix session whose Stop returned early left
no trace of why it was never completed. :func:`record_stop_early_return` logs
each return on the pinned logger at the reason's level and persists a
``session.stop_hook_early_return`` event when the session is DAEMON-proven
(plus the anomalous ``session_not_found``, whatever the origin). USER-origin
and unknown-origin sessions are logged at DEBUG and never persisted.

Recording is fail-open: it never raises, so the hook can never block on it
and the caller's existing page or stop still runs. Imports ``_constants``,
``cw.events`` and ``cw.models`` only; never ``locked``, ``load_state`` or
``sessions_lock``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, NamedTuple

from cw.cli.stop_hook._constants import _LOGGER_NAME, StopEarlyReturn
from cw.events import record_event
from cw.models import OrchestratorEventType, SessionOrigin

if TYPE_CHECKING:
    from types import TracebackType

    from cw.models import Session

logger = logging.getLogger(_LOGGER_NAME)

# WARNING means anomalous, INFO an expected deferral, DEBUG an expected
# non-event. A USER-origin or unknown session drops to DEBUG (except the
# anomalous session_not_found). The identity-less reasons are logged by
# ``payload`` before an identity exists, so they are not listed here.
_LEVELS: dict[StopEarlyReturn, int] = {
    StopEarlyReturn.BACKGROUND_TASKS_PENDING: logging.INFO,
    StopEarlyReturn.SESSION_NOT_FOUND: logging.WARNING,
    StopEarlyReturn.SESSION_SETTLED: logging.INFO,
    StopEarlyReturn.STALE_CLAUDE_SESSION: logging.INFO,
    StopEarlyReturn.USER_ORIGIN: logging.DEBUG,
    StopEarlyReturn.ROUTED_BACKGROUND_TASKS_PENDING: logging.INFO,
    StopEarlyReturn.LANDED_TERMINAL: logging.INFO,
    StopEarlyReturn.PARKED_ABANDONED: logging.INFO,
    StopEarlyReturn.STAGE_MISMATCH_REFUSED: logging.WARNING,
    StopEarlyReturn.SENTINEL_UNROUTABLE: logging.WARNING,
    StopEarlyReturn.NO_SENTINEL_DEFERRED: logging.INFO,
    StopEarlyReturn.GATE_JOB_RUNNING: logging.INFO,
}


class StopIdentity(NamedTuple):
    """What one Stop-hook fire knows about itself once its context resolved."""

    cw_session_id: str
    cwd: str
    claude_session_id: str | None
    client: str | None
    ticket_id: str | None
    background_task_count: int


class _FailOpen:
    """Log any ``Exception`` from the event write at WARNING and swallow it.

    Broader than ``OSError`` on purpose: the recorder runs before the
    ``rescued is None`` page and stop, so any raise would skip them. A context
    manager rather than ``except Exception`` (ruff BLE001 accepts that only
    with ERROR-level logging), the ``cw._flock._FailOpen`` precedent.
    ``KeyboardInterrupt``/``SystemExit`` are not ``Exception`` and propagate.
    """

    def __init__(self, reason: StopEarlyReturn, cw_session_id: str) -> None:
        self._reason = reason
        self._cw_session_id = cw_session_id

    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        if not isinstance(exc, Exception):
            return False
        logger.warning(
            "signal-stop early return not recorded: reason=%s session=%s error=%s",
            self._reason.value,
            self._cw_session_id,
            type(exc).__name__,
            exc_info=exc,
        )
        return True


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def build_stop_identity(
    hook_payload: dict[str, object],
    context: dict[str, object],
    cwd_value: str,
    cw_session_id: str,
    bg_count: int,
) -> StopIdentity:
    """Build the identity, narrowing every free-typed field to ``str | None``."""
    return StopIdentity(
        cw_session_id=cw_session_id,
        cwd=cwd_value,
        claude_session_id=_str_or_none(hook_payload.get("session_id")),
        client=_str_or_none(context.get("client")),
        ticket_id=_str_or_none(context.get("ticket_id")),
        background_task_count=bg_count,
    )


def _persisted(reason: StopEarlyReturn, session: Session | None) -> bool:
    if session is None:
        return reason is StopEarlyReturn.SESSION_NOT_FOUND
    return session.origin is SessionOrigin.DAEMON


def _level(reason: StopEarlyReturn, session: Session | None) -> int:
    if _persisted(reason, session):
        return _LEVELS[reason]
    return logging.DEBUG


def _payload(
    reason: StopEarlyReturn, identity: StopIdentity, session: Session | None
) -> dict[str, object]:
    """The closed key set; every key is always present."""
    return {
        "reason": reason.value,
        "session_id": identity.cw_session_id,
        "session_name": session.name if session is not None else None,
        "client": identity.client,
        "ticket_id": identity.ticket_id,
        "claude_session_id": identity.claude_session_id,
        "origin": session.origin.value if session is not None else None,
        "session_status": session.status.value if session is not None else None,
        "background_task_count": identity.background_task_count,
        "cwd": identity.cwd,
    }


def record_stop_early_return(
    reason: StopEarlyReturn, identity: StopIdentity, session: Session | None
) -> None:
    """Log this early return and persist it when the session is DAEMON-proven.

    Never raises: any failure (``record_event`` prunes the inbox and takes its
    flock) is logged at WARNING and swallowed, so the caller's existing page
    or daemon stop still runs.
    """
    logger.log(
        _level(reason, session),
        "signal-stop early return: reason=%s session=%s ticket=%s background_tasks=%d",
        reason.value,
        identity.cw_session_id,
        identity.ticket_id,
        identity.background_task_count,
    )
    if not _persisted(reason, session):
        return
    with _FailOpen(reason, identity.cw_session_id):
        record_event(
            OrchestratorEventType.SESSION_STOP_HOOK_EARLY_RETURN,
            _payload(reason, identity, session),
            correlation_id=identity.ticket_id or identity.cw_session_id,
        )
