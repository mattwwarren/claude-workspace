"""Hook-side read of a claude-native session's token usage (#4101, RFC 0022 M1).

:func:`_prepare_claude_usage` finds the session's main transcript and its
subagent transcripts with the existing resolvers (``transcripts`` candidates,
``cw._transcript.locate_transcript`` and ``subagent_transcript_paths``; no third
path resolver), hands them to the ``cw.claude_usage`` leaf reader, and logs one
warning per record that carries an unavailable reason. It reads files, so
``locked._prepare_usage_before_lock`` runs it before ``sessions_lock`` is taken
(ADR-0019). Imports ``transcripts`` and ``_constants``; never ``load_state`` or
``locked``. Logs the reason enum only, never transcript text.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from cw._transcript import locate_transcript, subagent_transcript_paths
from cw._util import claude_project_dir
from cw.claude_usage import read_transcript_usage
from cw.cli.stop_hook._constants import _LOGGER_NAME
from cw.cli.stop_hook.transcripts import _transcript_candidates
from cw.models.usage import USAGE_UNAVAILABLE_WARNING, UsageStage

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import Session
    from cw.models.usage import SessionUsage

logger = logging.getLogger(_LOGGER_NAME)

#: The ``role`` of the unavailable warning for a claude-native Stop-hook read.
CLAUDE_USAGE_ROLE: Final = "claude-native"


def _locate_main_transcript(
    snapshot: Session, cwd_value: str, claude_session_id: object
) -> Path | None:
    """The first existing candidate transcript (hook cwd, then worktree), or None."""
    if not isinstance(claude_session_id, str):
        return None
    for candidate in _transcript_candidates(
        snapshot, cwd_value, claude_session_id, claude_project_dir
    ):
        found = locate_transcript(
            project_dir=candidate.parent,
            claude_session_id=claude_session_id,
            surface_ref=None,
            started_at=snapshot.started_at,
        )
        if found is not None:
            return found
    return None


def _prepare_claude_usage(
    snapshot: Session,
    cwd_value: str,
    claude_session_id: object,
    ticket_id_value: object,
) -> SessionUsage:
    """Read *snapshot*'s transcript usage with no lock held.

    Always returns a record: an unlocatable or unreadable transcript is an
    UNAVAILABLE one (``transcript_missing`` / ``transcript_unreadable``), never
    zero. Emits one ``usage_unavailable`` warning whenever the record carries a
    reason, whatever the caller later does with it (a resume that keeps a
    better prior record still logs the shortfall).
    """
    main = _locate_main_transcript(snapshot, cwd_value, claude_session_id)
    subagents: list[Path] = []
    if main is not None and isinstance(claude_session_id, str):
        subagents = subagent_transcript_paths(main.parent, claude_session_id)
    usage = read_transcript_usage(main, subagents)
    if usage.unavailable_reason is not None:
        ticket = ticket_id_value if isinstance(ticket_id_value, str) else None
        logger.warning(
            USAGE_UNAVAILABLE_WARNING,
            CLAUDE_USAGE_ROLE,
            snapshot.id,
            ticket or "none",
            UsageStage.SESSION.value,
            usage.unavailable_reason.value,
        )
    return usage
