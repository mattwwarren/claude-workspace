"""What an idle session is observably waiting on, for ``cw queue peek`` (#4636).

A session can be idle because it is waiting: on a gate job, on a tool call or
subagent it has not heard back from, or on background work left running when its
turn ended. ``describe_wait`` names every such wait it can observe, and the
ladder never recommends stopping a session that has one. It reads the
worktree's gate jobs and hook context and changes nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from cw.gate_job_marker import live_gate_jobs
from cw.reconcile._shared._detectors import _SUBAGENT_SPAWNING_TOOL_NAMES
from cw.reconcile._shared._worktree_evidence import _agent_spawn_stamp_snapshot

if TYPE_CHECKING:
    import datetime as dt

    from cw.models import TicketTask

_SUBAGENT_WAIT = "subagent (Agent tool call)"
# The Stop hook counts background shells and subagents alike.
_BACKGROUND_WAIT = "background work (subagent or shell) pending at its last turn end"
_SECONDS_PER_MINUTE = 60.0


def _effective_worktree(task: TicketTask, info: dict[str, Any]) -> Path | None:
    """The task's worktree, else the session's: dispatch stamps only the latter."""
    if task.worktree_path is not None:
        return task.worktree_path
    raw = info.get("worktree_path")
    return Path(str(raw)) if raw is not None else None


def _tool_wait(name: str) -> str:
    """Name one unanswered call by its tool only; the command text stays out."""
    if name in _SUBAGENT_SPAWNING_TOOL_NAMES:
        return _SUBAGENT_WAIT
    return f"tool call `{name}`"


def _background_work_pending(
    task: TicketTask,
    worktree: Path,
    *,
    parent_idle_min: float | None,
    now: dt.datetime,
) -> bool:
    """Whether this session's last turn ended with background work running.

    The Stop hook's stamp counts only when it names this task's session and is
    no older than the parent's last assistant message: a later turn makes it
    history. An unknown parent idle time cannot date it, so it never counts.
    """
    if task.session_id is None or parent_idle_min is None:
        return False
    snapshot = _agent_spawn_stamp_snapshot(worktree, now)
    if snapshot is None:
        return False
    age_seconds, stamp_session_id = snapshot
    return (
        stamp_session_id == task.session_id
        and age_seconds / _SECONDS_PER_MINUTE <= parent_idle_min
    )


def describe_wait(
    task: TicketTask,
    info: dict[str, Any],
    *,
    parent_idle_min: float | None,
    now: dt.datetime,
) -> str | None:
    """Return every wait observed for *task*, joined with ", ", or None.

    *info* is the parsed transcript dict; ``pending_tools`` lists its unanswered
    tool calls and ``worktree_path`` the session's worktree. *parent_idle_min*
    is the session's own idle time, before a child transcript rescues it.
    """
    worktree = _effective_worktree(task, info)
    waits: list[str] = []
    if worktree is not None:
        waits += [f"gate job `{job.name}`" for job in live_gate_jobs(worktree)]
    waits += [_tool_wait(name) for name in info.get("pending_tools", [])]
    if worktree is not None and _background_work_pending(
        task, worktree, parent_idle_min=parent_idle_min, now=now
    ):
        waits.append(_BACKGROUND_WAIT)
    return ", ".join(dict.fromkeys(waits)) or None
