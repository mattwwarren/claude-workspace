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
    from cw.models import ClientConfig, TicketTask
    from cw.ticket_snapshot import SnapshotContext

_log = logging.getLogger(__name__)


def session_round_for(
    client: ClientConfig,
    task: TicketTask,
    *,
    engine_configured: bool,
    posts: TurnLog,
) -> SessionRound | None:
    """The one-turn round *task*'s lane runs; ``None`` for the other two modes.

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
    return SessionRound(client, task, posts) if mode == "one_turn" else None


def loop_snapshot_context(
    snapshots: SnapshotContext, session_round: SessionRound | None
) -> SnapshotContext:
    """The ticket context the review passes resolve through, confirm rounds included.

    Off GitHub a session reads the ticket and submits it, so its passes read the
    stored snapshot and run no courier turn. Every other round keeps *snapshots*.
    """
    if session_round is None or snapshots.github:
        return snapshots
    return dataclasses.replace(snapshots, resolve=read_for_stage)


__all__ = ["loop_snapshot_context", "session_round_for"]
