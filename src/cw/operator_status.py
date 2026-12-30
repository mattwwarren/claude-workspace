"""The cw-operator ``status`` rows: parked and stuck dev-queue rows in scope (#3979).

Read-only. A row is listed when it sits in the connection's scope
(:func:`cw.attention_watch.row_in_scope`) and is either parked
(:data:`cw.attention_watch.PARKED_STATUSES`) or PENDING and held by a
needs-action block right now (:func:`cw.stuck_pending.scan_pending`; unlike
the ``task.pending_stuck`` push, no 15-minute age applies).

Field mapping (one :class:`~cw.models.subscription.StatusRow` per row):

- parked: ``disposition`` is the row's machine code, ``held`` is membership in
  ``HOLD_DISPOSITIONS``, ``code`` is null, ``reason`` is ``blocked_reason`` and
  ``next_command`` comes from the row's next commands (null if that fails);
- stuck: ``code``, ``reason`` and ``next_command`` are the
  :class:`~cw.stuck_pending.PendingBlock`'s ``code``, ``detail`` and
  ``command``; ``held`` is false;
- both: ``pr_url`` is the row's PR, else the adopted PR, and ``marked_by``
  lists the 8-character ids of OTHER connections holding a matching mark,
  ordered by their ``connected_at``.

Rows are parked first, then stuck, each by ``(lane, ticket_id)``; there is no
cap.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.attention_stream import next_command_for_row
from cw.attention_watch import PARKED_STATUSES, row_in_scope
from cw.dev_queue.dispositions import HOLD_DISPOSITIONS
from cw.exceptions import CwError
from cw.models import QueueItemStatus
from cw.models.subscription import (
    RowState,
    StatusRow,
    StatusView,
    SubscriptionView,
)
from cw.stuck_pending import scan_pending
from cw.subscription_matching import (
    mark_hits,
    overlaps,
    pr_number_of,
    row_pr_url,
    scope_of,
)
from cw.ticket_view import ViewSources

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from cw.models import CwState, DevQueueStore, TicketTask
    from cw.stuck_pending import PendingBlock
    from cw.subscription_registry import Connection

logger = logging.getLogger(__name__)


def _marked_by(
    row: TicketTask, connection_id: str, connections: Sequence[Connection]
) -> list[str]:
    number = pr_number_of(row_pr_url(row))
    prs = {number} if number is not None else set()
    return [
        peer.short_id
        for peer in connections
        if peer.connection_id != connection_id
        and any(mark_hits(m, row.client, row.ticket_id, prs) for m in peer.marks)
    ]


def _safe_next_command(
    row: TicketTask, state: list[CwState], sources: ViewSources
) -> str | None:
    try:
        return next_command_for_row(row, state, sources)
    except (CwError, OSError, ValueError):
        # One row's state or config read failing must not fail the whole
        # status read (pydantic's ValidationError is a ValueError).
        logger.warning(
            "cw-operator status: no next command for %s (client %r)",
            row.ticket_id,
            row.client,
            exc_info=True,
        )
        return None


def _parked_row(
    row: TicketTask,
    next_command: str | None,
    marked_by: list[str],
) -> StatusRow:
    return StatusRow(
        ticket_id=row.ticket_id,
        client=row.client,
        lane=row.lane,
        state=RowState.PARKED,
        status=row.status,
        disposition=row.disposition,
        held=row.disposition in HOLD_DISPOSITIONS,
        code=None,
        reason=row.blocked_reason,
        next_command=next_command,
        pr_url=row_pr_url(row),
        marked_by=marked_by,
    )


def _stuck_row(row: TicketTask, block: PendingBlock, marked_by: list[str]) -> StatusRow:
    return StatusRow(
        ticket_id=row.ticket_id,
        client=row.client,
        lane=row.lane,
        state=RowState.STUCK,
        status=QueueItemStatus.PENDING,
        disposition=row.disposition,
        held=False,
        code=block.code,
        reason=block.detail,
        next_command=block.command,
        pr_url=row_pr_url(row),
        marked_by=marked_by,
    )


def build_status_rows(
    connection: Connection,
    store: DevQueueStore,
    connections: Sequence[Connection],
    *,
    now: datetime,
) -> list[StatusRow]:
    """The parked and stuck rows in *connection*'s scope; empty with no scope."""
    scope = scope_of(connection)
    if scope is None:
        return []
    own = connection.connection_id
    in_scope = [
        row for row in store.by_client(scope.client) if row_in_scope(row, scope)
    ]
    state: list[CwState] = []
    sources = ViewSources()
    parked = [
        _parked_row(
            row,
            _safe_next_command(row, state, sources),
            _marked_by(row, own, connections),
        )
        for row in in_scope
        if row.status in PARKED_STATUSES
    ]
    by_ticket = {row.ticket_id: row for row in in_scope}
    stuck = [
        _stuck_row(row, probe.block, _marked_by(row, own, connections))
        for probe in scan_pending(
            [r for r in in_scope if r.status == QueueItemStatus.PENDING], now=now
        )
        if probe.block is not None
        and (row := by_ticket.get(probe.view.ticket_id)) is not None
    ]
    return sorted(parked, key=lambda r: (r.lane, r.ticket_id)) + sorted(
        stuck, key=lambda r: (r.lane, r.ticket_id)
    )


def _peer_view(peer: Connection, client: str | None) -> SubscriptionView:
    """*peer*'s view holding only the marks made in *client*.

    A mark keeps the client it was made in after a later subscribe, so an
    unfiltered view would show the caller another client's ids
    (ARCHITECTURE.md §7 principle 12).
    """
    view = peer.view()
    marks = [mark for mark in view.marks if mark.client == client]
    return view.model_copy(update={"marks": marks})


def build_status_view(
    connection: Connection,
    connections: Sequence[Connection],
    store: DevQueueStore,
    *,
    now: datetime,
) -> StatusView:
    """*connection*'s subscription, its rows, and the connections it overlaps."""
    peers = [
        _peer_view(peer, connection.client)
        for peer in connections
        if peer.connection_id != connection.connection_id
        and overlaps(connection, peer, store)
    ]
    return StatusView(
        subscription=connection.view(),
        rows=build_status_rows(connection, store, connections, now=now),
        peers=peers,
    )
