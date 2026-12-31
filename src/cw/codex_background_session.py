"""Choosing the one-session codex review round for a background run (#4603).

Split from :mod:`cw.codex_background`, which is near its size pin. The round
itself is :mod:`cw.codex_review._session_round`.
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
    from cw.ticket_snapshot import SnapshotContext

_log = logging.getLogger(__name__)


def session_round_for(
    client: ClientConfig,
    task: TicketTask,
    *,
    engine: EngineRoundSpec | None,
    posts: TurnLog,
) -> SessionRound | None:
    """The one-turn round *task*'s lane runs; ``None`` for the other two modes.

    A repo review engine wins over the lane key. *posts* collects what the
    session's turns report posting.
    """
    if engine is not None:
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
    return SessionRound(client, task, posts) if mode == "one_turn" else None


def loop_snapshot_context(
    snapshots: SnapshotContext, session_round: SessionRound | None
) -> SnapshotContext:
    """The ticket context the fix loop's review passes resolve through.

    Off GitHub a session reads the ticket and submits it, so its passes read the
    stored snapshot and run no courier turn. Every other loop keeps *snapshots*.
    """
    if session_round is None or snapshots.github:
        return snapshots
    return dataclasses.replace(snapshots, resolve=read_for_stage)


__all__ = ["loop_snapshot_context", "session_round_for"]
