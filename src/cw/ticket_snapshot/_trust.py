"""Which comment of a ticket snapshot binds, as ``cw ticket snapshot`` reports it.

RFC 0028 C1c (#4646). One comment can direct a run: the pre-flight resolutions. A
stage cannot judge from prose which one that is, so the helper reports it per
comment and the stage reads the answer. The answer is the trust evaluator's
(:mod:`cw.ticket_snapshot._binding`): this module adds no rule about who binds.

Each entry holds the comment ``id``, whether it is ``binding`` and the ``reason``.
``body_resolutions_bind`` says the same for a resolutions section in the ticket
body, from the author alone: whether the body has one is the stage's to read
(#4653).

Not detected: a comment the session left out, altered text, or a misreported
author id.

Not re-exported from :mod:`cw.ticket_snapshot`: only ``cw ticket snapshot`` uses it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.ticket_snapshot._binding import (
    BindReason,
    Purpose,
    binding_reason,
    body_binds,
)

if TYPE_CHECKING:
    from collections.abc import Collection

    from cw.ticket_snapshot._binding import SnapshotContext
    from cw.ticket_snapshot._models import TicketSnapshot


def build_trust_report(
    snapshot: TicketSnapshot,
    ctx: SnapshotContext,
    *,
    claimed_ids: Collection[str],
    claim_hold: bool,
    readable: bool,
) -> dict[str, object]:
    """The ``trust`` object: one entry per comment, in snapshot order.

    *readable* is False when the row's claims or its previous snapshot could not
    be read: no comment binds then, and every reason is ``undetermined``. No
    comment body or author name is included.
    """
    entries: list[dict[str, object]] = []
    for comment in snapshot.comments:
        reason = (
            binding_reason(
                comment,
                ctx,
                Purpose.PREFLIGHT_RESOLUTIONS,
                claimed_ids=claimed_ids,
                claim_hold=claim_hold,
            )
            if readable
            else BindReason.UNDETERMINED
        )
        entries.append(
            {
                "id": comment.id,
                "binding": reason is BindReason.BOUND,
                "reason": reason.value,
            }
        )
    return {
        "body_resolutions_bind": body_binds(snapshot, ctx),
        "comments": entries,
    }
