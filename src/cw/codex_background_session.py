"""Choosing the one-session review round a run's lane asks for (#4603, #4702).

Split from :mod:`cw.codex_background`, which is near its size pin, and shared
with ``cw review confirm`` and ``delta-confirm``. The round itself is
:mod:`cw.codex_review._session_round` or :mod:`cw.claude_review._session`.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import TYPE_CHECKING

from cw.codex_lane_config import _resolve_codex_review_per_role
from cw.codex_review import SessionRound
from cw.ticket_snapshot import read_for_stage

if TYPE_CHECKING:
    from cw.codex_plan._turn_io import TurnLog
    from cw.codex_review._engine_round import EngineRoundSpec
    from cw.models import ClientConfig, TicketTask
    from cw.ticket_snapshot import SnapshotContext, TicketSnapshot

_log = logging.getLogger(__name__)


def session_round_for(
    client: ClientConfig,
    task: TicketTask,
    *,
    engine_configured: bool,
    posts: TurnLog,
) -> SessionRound | None:
    """The candidate session for a built-in one-turn or repository engine run.

    A repo review engine wins over the lane key. *posts* collects what the
    session's turns report posting.
    """
    if engine_configured:
        mode = "engine"
    elif _resolve_codex_review_per_role(client, task):
        mode = "per_role"
    else:
        mode = "one_turn"
    _log.info(
        "codex review round mode=%s ticket=%s client=%s lane=%s",
        mode,
        task.ticket_id,
        client.name,
        task.lane,
    )
    return SessionRound(client, task, posts) if mode != "per_role" else None


def active_session(
    candidate: SessionRound | None, engine: EngineRoundSpec | None
) -> SessionRound | None:
    """Only a materialized manifest routes an engine pass through legacy roles."""
    return None if engine is not None and engine.mode == "roles" else candidate


def loop_snapshot_context(
    snapshots: SnapshotContext,
    session_round: SessionRound | None,
    engine: EngineRoundSpec | None = None,
) -> SnapshotContext:
    """The ticket context the review passes resolve through, confirm rounds included.

    Off GitHub a session reads the ticket and submits it, so its passes read the
    stored snapshot and run no courier turn. Every other round keeps *snapshots*.
    """
    if session_round is None or snapshots.github:
        return snapshots
    if engine is None:
        return dataclasses.replace(snapshots, resolve=read_for_stage)

    def resolve(task: TicketTask, stage: str) -> TicketSnapshot | None:
        # Materialization can change the mode between passes.
        if active_session(session_round, engine) is not None:
            return read_for_stage(task, stage)
        return snapshots.resolve(task, stage)

    return dataclasses.replace(snapshots, resolve=resolve)


__all__ = ["active_session", "loop_snapshot_context", "session_round_for"]
