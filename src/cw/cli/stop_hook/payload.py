"""Stop-hook stdin payload and ``cw-context.json`` resolution.

The first step of every ``cw signal-stop`` fire: read the hook JSON from
stdin, then the worktree's ``cw-context.json``, and return ``None`` (a no-op)
on any missing or ill-typed field. Each such return is identity-less (no cw
session id is known yet), so it is logged on the pinned logger and never
persisted (#4034). Imports ``_constants`` only, for the logger name and the
early-return reasons. Split out of the flat ``cli/stop_hook.py`` (#2496).
"""

from __future__ import annotations

import logging
from pathlib import Path

from cw._hook_context import _read_cw_context
from cw.cli._hook_io import _read_hook_stdin_json
from cw.cli.stop_hook._constants import _LOGGER_NAME, StopEarlyReturn
from cw.models import HOOK_CONTEXT_RELATIVE_PATH

logger = logging.getLogger(_LOGGER_NAME)


def _log_identityless_return(level: int, reason: StopEarlyReturn, cwd: object) -> None:
    logger.log(level, "signal-stop early return: reason=%s cwd=%s", reason.value, cwd)


def _read_stop_hook_payload() -> tuple[dict[str, object], str] | None:
    """Read the Stop-hook JSON from stdin and extract its ``cwd``.

    Returns ``(hook_payload, cwd_value)`` when stdin holds a JSON object with a
    string ``cwd``, else ``None``. Best-effort: every failure mode (unreadable
    stdin, empty body, malformed JSON, missing cwd) is a no-op, logged at
    WARNING (#4034).
    """
    hook_payload = _read_hook_stdin_json()
    if hook_payload is None:
        _log_identityless_return(
            logging.WARNING, StopEarlyReturn.STDIN_UNREADABLE, None
        )
        return None
    cwd_value = hook_payload.get("cwd")
    if not isinstance(cwd_value, str):
        _log_identityless_return(logging.WARNING, StopEarlyReturn.CWD_MISSING, None)
        return None
    return hook_payload, cwd_value


def _log_context_failure(cwd_value: str) -> None:
    """Tell a missing context (a non-cw session, DEBUG) from a broken one."""
    if Path(cwd_value, HOOK_CONTEXT_RELATIVE_PATH).is_file():
        _log_identityless_return(
            logging.WARNING, StopEarlyReturn.CONTEXT_UNREADABLE, cwd_value
        )
    else:
        _log_identityless_return(
            logging.DEBUG, StopEarlyReturn.CONTEXT_MISSING, cwd_value
        )


def _resolve_signal_stop_context() -> (
    tuple[dict[str, object], dict[str, object], str, str] | None
):
    """Read and validate the Stop-hook payload + cw-context.json.

    Returns ``(hook_payload, context, cwd_value, cw_session_id)`` when every
    required field is present and well-typed, else ``None`` (a no-op so hook
    execution never blocks claude from exiting). Each failure is logged once,
    where it is detected. See :func:`signal_stop`.
    """
    payload = _read_stop_hook_payload()
    if payload is None:
        return None
    hook_payload, cwd_value = payload

    context = _read_cw_context(cwd_value)
    if context is None:
        _log_context_failure(cwd_value)
        return None

    cw_session_id = context.get("session_id")
    if not isinstance(cw_session_id, str):
        _log_identityless_return(
            logging.WARNING, StopEarlyReturn.CONTEXT_SESSION_ID_INVALID, cwd_value
        )
        return None

    return hook_payload, context, cwd_value, cw_session_id
