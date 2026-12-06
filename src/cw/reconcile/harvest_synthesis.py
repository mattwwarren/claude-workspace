"""Per-backend result synthesis for the local harvest sweep (#2369, #2512, #3995).

Split out of ``cw.reconcile.local`` (GitHub #2565) to keep that module under
the size ceiling. ``local.py`` imports from here; nothing here imports from
``local.py``.

A dead ``local_liveness`` process leaves no sentinel, so the harvest builds
one from what the backend left behind: the JSONL log for opencode. The aider
backend was removed (#3995), but a recorded ``aider`` handle must still load:
a handle written before the ``backend`` field existed migrates to an explicit
``"aider"`` (#2369), and some of those were really opencode runs. A recorded
``aider`` is therefore verified against the worktree's launch logs
(:func:`_resolve_harvest_backend`); an unproven backend parks the row instead
of guessing.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING, cast

from cw.blocked_result import (
    LOCAL_EXECUTOR_FAILURE_ACTION,
    UNEXPECTED_ERROR,
    make_blocked,
)
from cw.models import OPENCODE_BACKEND
from cw.opencode_runner import (
    OPENCODE_LOG_RELATIVE_PATH,
    stage_entry_marker,
    synthesize_opencode_result,
)
from cw.opencode_runner import (
    make_blocked as make_opencode_blocked,
)

if TYPE_CHECKING:
    from cw.auto_dev_result import AutoDevResult
    from cw.models import (
        LocalLivenessBackend,
        Session,
        TicketTask,
    )

# The warnings below were emitted from ``cw.reconcile.local`` before the split,
# and operators filter on that logger name. Pinned, never ``__name__``, so the
# move does not silently rename it (the ``cw.cli.stop_hook._constants`` rule).
_LOGGER_NAME = "cw.reconcile.local"
_log = logging.getLogger(_LOGGER_NAME)

# Legacy: the removed aider backend, still a valid recorded handle backend so
# persisted ``sessions.json`` rows load (#3995).
AIDER_BACKEND: LocalLivenessBackend = "aider"
# The launch log a genuine aider run always left behind (#2512). It is no
# longer written; the harvest only probes its presence on a legacy handle.
_LEGACY_AIDER_LOG_RELATIVE_PATH: Path = Path(".cw", "aider.log")


def _log_exists(worktree: Path, relative_path: Path) -> bool:
    """True iff *relative_path* exists under *worktree*; ``OSError`` reads as absent."""
    with contextlib.suppress(OSError):
        return (worktree / relative_path).exists()
    return False


def _resolve_harvest_backend(
    backend: LocalLivenessBackend,
    session: Session,
    task: TicketTask,
    worktree: Path,
) -> LocalLivenessBackend | None:
    """The backend that really launched *session*, or ``None`` if it cannot be proven.

    A ``local_liveness`` handle written before the ``backend`` field existed
    (#2369) migrates to an explicit ``"aider"`` that is byte-identical to a
    genuine aider handle, so a recorded ``"aider"`` is verified here, from facts
    outside the handle (GitHub #2512). Log *contents* are never read; only
    presence is probed. Rules, in order:

    1. Recorded ``opencode`` / ``codex``: returned unchanged.
    2. Recorded ``aider``: only ``.cw/opencode.log`` present means it was an
       opencode run, so ``"opencode"`` (with one ``harvest_backend_overridden``
       warning). Every other combination (only ``.cw/aider.log``, both logs,
       neither) is ``None``: the aider executor was removed (#3995), so there
       is nothing left to synthesize a result from.
    """
    if backend != AIDER_BACKEND:
        return backend
    has_opencode_log = _log_exists(worktree, OPENCODE_LOG_RELATIVE_PATH)
    has_aider_log = _log_exists(worktree, _LEGACY_AIDER_LOG_RELATIVE_PATH)
    if not has_opencode_log or has_aider_log:
        return None
    _log.warning(
        "harvest_backend_overridden: session=%s ticket=%s recorded=aider"
        " effective=opencode (only .cw/opencode.log present; GitHub #2512)",
        session.id,
        task.ticket_id,
    )
    return cast("LocalLivenessBackend", OPENCODE_BACKEND)


# Operator hint on the blocked result parked for a backend that could not be proven.
_UNPROVEN_BACKEND_NEXT_ACTIONS: list[str] = [LOCAL_EXECUTOR_FAILURE_ACTION]
# Under the 200-char cap the blocked-reason breadcrumb renders (#2512).
_UNPROVEN_BACKEND_DETAILS = (
    "The executor backend could not be proven from the liveness handle or the"
    " worktree launch logs, so no result was synthesized."
    " A recorded aider backend was removed (#3995)."
)


def _synthesize_harvest_sentinel(
    worktree: Path,
    task: TicketTask,
    base_branch: str,
    session_id: str,
    backend: LocalLivenessBackend | None,
) -> AutoDevResult:
    """Synthesize the harvest sentinel for the resolved *backend*.

    Opencode parses its JSONL log (:func:`synthesize_opencode_result`). Any
    other backend, including ``None`` (unproven, see
    :func:`_resolve_harvest_backend`), never synthesizes: it returns a blocked
    ``unexpected_error`` result at the row's own entry marker, which the
    existing routing parks BLOCKED_ON_USER and pages. An ``OSError`` reading
    one candidate's log must not abort the entire harvest sweep: it returns a
    blocked result at the row's entry marker (never a later one, which would
    walk the pointer, never ``stage2_impl`` on a non-IMPL row) and logs the
    exception.
    """
    stage_reached = stage_entry_marker(task.stage.value)
    if backend != cast("LocalLivenessBackend", OPENCODE_BACKEND):
        return make_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=UNEXPECTED_ERROR,
            details=_UNPROVEN_BACKEND_DETAILS,
            stage_reached=stage_reached,
            next_actions=_UNPROVEN_BACKEND_NEXT_ACTIONS.copy(),
        )
    del base_branch  # The sentinel comes from the JSONL log, never from git.
    try:
        return synthesize_opencode_result(
            task=task, worktree=worktree, session_id=session_id
        )
    except OSError:
        _log.warning(
            "harvest_synthesis_failed: session=%s ticket=%s backend=%s;"
            " parking at the row's stage (GitHub #2512)",
            session_id,
            task.ticket_id,
            backend,
            exc_info=True,
        )
        return make_opencode_blocked(
            ticket_id=task.ticket_id,
            worktree=worktree,
            reason=UNEXPECTED_ERROR,
            stage_reached=stage_reached,
        )
