"""Whether a Stop's only background work is teammates that have finished (#4597).

A named subagent runs as an in-process teammate: it goes idle instead of
returning and stays in the Stop payload's ``background_tasks`` for as long as
the session lives. An idle and a working teammate read the same there, so
:func:`idle_teammates_only` asks the harness's job state, where an entry gains
``doneAt`` once its turn ends (ADR-0003 amendment #4597).

Every doubt reads as "working": an unreadable job state, an entry of any other
type, or any agent or shell without ``doneAt``, listed in the payload or not.
A second read after a short delay catches a teammate that is just being woken.
That delay can only hold a completion back, never cause one (ADR-0014).

Runs with no lock held. Imports ``_constants``, ``locked`` and
``staged_emit``.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, NamedTuple

from cw.cli._hook_io import _context_str
from cw.cli.stop_hook._constants import _LOGGER_NAME
from cw.cli.stop_hook.locked import _headless_context, _is_foreign_hook
from cw.cli.stop_hook.staged_emit import _peek_staged_emit_result
from cw.native_daemon import _is_native_surface_ref, read_supervisor_fan
from cw.reconcile import _sentinel_partial_route_consumed

if TYPE_CHECKING:
    from cw.models import Session
    from cw.native_daemon import SupervisorFan

logger = logging.getLogger(_LOGGER_NAME)

_TEAMMATE_TYPE = "teammate"
# A woken teammate lost ``doneAt`` within 0.6 s in the #4597 captures.
_SECOND_READ_DELAY_SECONDS = 2.0


class _Teammates(NamedTuple):
    """The session a Stop belongs to and the teammate ids its payload lists.

    ``ids`` holds ``None`` for a teammate entry with no usable id.
    """

    session_id: str
    surface_ref: str
    ids: list[str | None]


def _result_state(
    hook_payload: dict[str, object],
    context: dict[str, object],
    snapshot: Session,
) -> str | None:
    """``"staged"`` or ``"routed"`` when this worker has its result, else None."""
    if not _headless_context(context) or _is_foreign_hook(
        snapshot, hook_payload.get("session_id")
    ):
        return None
    if _peek_staged_emit_result(context):
        return "staged"
    return "routed" if _sentinel_partial_route_consumed(snapshot) else None


def _teammate_ids(entries: list[object]) -> list[str | None]:
    """The id of each teammate entry, ``None`` where it is not a usable string."""
    raw_ids = [
        entry.get("id")
        for entry in entries
        if isinstance(entry, dict) and entry.get("type") == _TEAMMATE_TYPE
    ]
    return [raw if isinstance(raw, str) and raw else None for raw in raw_ids]


def _settled_fan(teammates: _Teammates, *, read: int) -> SupervisorFan | None:
    """Read job state once; return it only when nothing in it is still working."""
    fan = read_supervisor_fan(teammates.surface_ref)
    if fan is None or any(tid not in fan.agents for tid in teammates.ids):
        # The undocumented shape this rule rests on is not there: say so, or a
        # harness change would quietly turn the rule off.
        logger.warning(
            "idle_teammate_rule job_state_unexpected: session=%s surface_ref=%s "
            "teammates=%d read=%d reason=%s",
            teammates.session_id,
            teammates.surface_ref,
            len(teammates.ids),
            read,
            "unavailable" if fan is None else "entry_missing",
        )
        return None
    agents_done = all(fan.agents.values())
    if agents_done and not fan.open_shell:
        return fan
    logger.debug(
        "idle_teammate_rule waiting: session=%s surface_ref=%s read=%d reason=%s",
        teammates.session_id,
        teammates.surface_ref,
        read,
        "shell_busy" if agents_done else "agent_busy",
    )
    return None


def idle_teammates_only(
    hook_payload: dict[str, object],
    context: dict[str, object],
    snapshot: Session | None,
) -> bool:
    """True when a finished worker is held open only by idle teammates (#4597).

    Requires a headless context, this session's own Stop, a native surface, a
    staged or already-routed result, a ``background_tasks`` list holding
    nothing but teammates, and a job state in which every agent and shell has
    finished, on two reads :data:`_SECOND_READ_DELAY_SECONDS` apart. Sleeps
    only when the first read passes.
    """
    surface_ref = None if snapshot is None else snapshot.surface_ref
    if (
        snapshot is None
        or surface_ref is None
        or not _is_native_surface_ref(surface_ref)
    ):
        return False
    result = _result_state(hook_payload, context, snapshot)
    entries = hook_payload.get("background_tasks")
    if result is None or not isinstance(entries, list):
        return False
    teammates = _Teammates(snapshot.id, surface_ref, _teammate_ids(entries))
    if not teammates.ids:
        return False
    # Read before the veto below, so a missing job state is warned about even
    # when another entry already holds the session.
    if _settled_fan(teammates, read=1) is None or len(teammates.ids) != len(entries):
        return False
    time.sleep(_SECOND_READ_DELAY_SECONDS)
    fan = _settled_fan(teammates, read=2)
    if fan is None:
        return False
    logger.info(
        "idle_teammate_rule fired: session=%s surface_ref=%s ticket=%s "
        "teammates=%d agents=%d result=%s",
        teammates.session_id,
        teammates.surface_ref,
        _context_str(context, "ticket_id"),
        len(teammates.ids),
        len(fan.agents),
        result,
    )
    return True
