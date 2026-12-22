"""Operator resolutions recorded on a dev-queue row (GitHub #2702).

``cw dev-queue resolve`` appends one :class:`OperatorResolution` per distinct
set of answers the operator gives to a plan-stage park. The list lives on
:attr:`cw.models.TicketTask.operator_resolutions` and is threaded into the
next worker's ``.claude/cw-context.json`` as
``queue_metadata.operator_resolutions``, where the plan stage reads it as
binding resolutions. The IMPL stage receives them through the derived
``queue_metadata.operator_directions`` key (a rendering built at spawn, not a
stored key) and the codex IMPL prompt section (#3761), merged with the row's
operator constraints oldest first: the later-recorded entry governs on the same
point, and entries are never deleted (retraction is #2968).

Its own small module (the ``park_comment_marker`` precedent) so
``models/tasks.py`` gains only the field. Not re-exported from ``cw.models``:
consumers import this module directly.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

OPERATOR_RESOLUTIONS_KEY = "operator_resolutions"
"""The ``queue_metadata`` wire key ``spawn`` threads the row's list under."""


class OperatorResolution(BaseModel):
    """One ``cw dev-queue resolve`` entry: the operator's decisions, verbatim.

    ``round`` is the 1-based row-local ordinal of the entry (the list's
    length after appending it), not the plan stage's park-round counter.
    """

    # NOT extra=forbid — persisted/runtime state, see #1200
    text: str
    recorded_at: datetime
    actor: str
    round: int = Field(ge=1)
    #: The session the row was parked on when this entry was recorded (#4506);
    #: ``None`` when it had none or the entry predates the field. cw's own
    #: attribution fact: it never reaches ``queue_metadata``. Left out of the
    #: dump while unset, so an entry without one is stored as before.
    parked_session_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
