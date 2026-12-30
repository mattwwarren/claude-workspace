"""A tracker comment a session reported posting (RFC 0028 H2, GitHub #4598).

A stage result lists the comments its session posted
(``AutoDevResult.posted_comment_ids``). cw keeps one :class:`ClaimedComment`
per id on :attr:`cw.models.TicketTask.posted_comments`; entries are never
removed. A claim only restricts: the claimed comment cannot supply the binding
pre-flight resolutions, and it approves, resolves and waives nothing. The rules
that read the list live in :mod:`cw.posted_comments`.

Its own small module (the ``park_comment_marker`` precedent) so the row model
gains only the field. Not re-exported from ``cw.models``: consumers import this
module directly. Named apart from ``cw.tracker_io``'s ``PostedComment``, which
is one courier turn's report and is never persisted.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from cw.models.enums import Stage


class ClaimedComment(BaseModel):
    """One comment id a session reported, and what cw has established about it."""

    # NOT extra=forbid — persisted/runtime state, see #1200
    #: As reported; rewritten to the GitHub node id when a lookup matches it.
    comment_id: str
    session_id: str
    stage: Stage
    #: A lookup completed successfully, whatever it found.
    looked_up: bool = False
    #: That lookup found no such comment, which releases the GitHub hold.
    no_match: bool = False
    #: The last lookup attempt, failed or not; orders the tick's retries.
    last_attempt_at: datetime | None = None
    #: ``ticket.claimed_comment_unmarked`` was recorded for this id.
    unmarked_reported: bool = False
