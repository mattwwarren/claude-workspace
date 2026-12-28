"""One approval gate a gate recipe released (RFC 0028 P5, GitHub #4605).

A gate recipe (RFC 0009) clears a plan or review gate without a person. cw
records each release on :attr:`cw.models.TicketTask.gate_releases` in the same
save as the approval, with the predicate values that licensed it. The
``gate.auto_approved`` event carries the same values. The next worker reads the
list from ``queue_metadata.gate_releases`` and names the release in its own
ticket comment; cw posts nothing itself.

Its own small module (the ``posted_comment`` precedent) so the row model gains
only the field. Not re-exported from ``cw.models``: consumers import this module
directly.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from cw.models.enums import Stage

GATE_RELEASES_KEY = "gate_releases"
"""The row field name and the ``queue_metadata`` wire key."""


class GateRelease(BaseModel):
    """Which recipe released which gate, when, and on what predicate values."""

    # NOT extra=forbid — persisted/runtime state, see #1200
    recipe: str
    #: The stage whose gate was released, not the stage the row moved to.
    from_stage: Stage
    #: The session whose result the predicate read.
    session_id: str
    #: The same values as the event's ``predicate_snapshot``.
    predicate_snapshot: dict[str, object]
    released_at: datetime
