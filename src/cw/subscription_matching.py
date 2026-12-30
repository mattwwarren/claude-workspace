"""Per-connection push filtering, presence and overlap for cw-operator (#3979).

One predicate, :func:`matches`, decides both what a connection is pushed and
whether ``GET /operator/presence`` answers yes, so the two cannot disagree
(R2). It is the ``cw orchestrate watch`` scope rule
(:func:`cw.attention_watch.payload_in_scope`) over the payload, generic over
event type (R3), with two additions:

- the outbox events name their ticket ``ticket``, not ``ticket_id``; that key
  is read when ``ticket_id`` is absent;
- ``pr.registered`` with no client goes to every connection that has one
  (the one client-less exception the proxy filter already made).

A connection subscribed to nothing matches nothing. Every event with no
client other than ``pr.registered`` is dropped, because the client filter is
the cross-client isolation boundary (ARCHITECTURE.md §7 principle 12).

Nothing here reads or writes state on its own: the caller passes the
dev-queue snapshot and the registry snapshot. Shaping never alters the
on-disk channel log; it returns a new envelope for one connection.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from cw.attention_watch import (
    RowIndex,
    ScopeSource,
    WatchScope,
    payload_in_scope,
    row_in_scope,
)
from cw.gh.pr_reads import parse_pr_url
from cw.models import DevQueueStore

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from cw.models import TicketTask
    from cw.models.subscription import Mark
    from cw.subscription_registry import Connection

PR_REGISTERED = "pr.registered"
_DIGEST_KEY = "digest"


def digest_title(count: int) -> str:
    """The digest title, shared by the build and the per-connection filter."""
    return f"Operator: {count} ticket(s) awaiting operator attention"


def scope_of(connection: Connection) -> WatchScope | None:
    """The watch scope a connection holds; None when it is subscribed to nothing."""
    if connection.client is None:
        return None
    narrowed = bool(connection.lanes or connection.tickets)
    return WatchScope(
        client=connection.client,
        lanes=connection.lanes,
        tickets=connection.tickets,
        all_lanes=False,
        source=ScopeSource.FLAGS if narrowed else ScopeSource.CLIENT,
    )


def _text(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _ticket_of(payload: Mapping[str, Any]) -> str | None:
    return _text(payload, "ticket_id") or _text(payload, "ticket")


def _normalised(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """*payload* with ``ticket_id`` taken from ``ticket`` when it has none."""
    if _text(payload, "ticket_id") is None and (ticket := _text(payload, "ticket")):
        return {**payload, "ticket_id": ticket}
    return payload


def matches(
    scope: WatchScope | None, payload: Mapping[str, Any], rows: RowIndex
) -> bool:
    """Whether a connection holding *scope* is pushed *payload*."""
    if scope is None:
        return False
    if payload.get("event") == PR_REGISTERED and not payload.get("client"):
        return True
    return payload_in_scope(_normalised(payload), scope, rows)


def is_present(
    connections: Iterable[Connection], *, client: str, lane: str, ticket: str
) -> bool:
    """True iff a live connection of *client* would be pushed this ticket's event.

    The lane is given, so the rule needs no dev-queue read.
    """
    payload = {"client": client, "lane": lane, "ticket_id": ticket}
    rows = RowIndex(DevQueueStore(), client)
    return any(
        matches(scope_of(c), payload, rows) for c in connections if c.client == client
    )


def row_pr_url(row: TicketTask) -> str | None:
    """The row's PR: its own ``pr_url``, else the adopted PR's."""
    return row.pr_url if row.pr_url is not None else row.adopted_pr_url


def pr_number_of(url: object) -> int | None:
    if not isinstance(url, str) or not url:
        return None
    parsed = parse_pr_url(url)
    return parsed[1] if parsed is not None else None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _pr_numbers(payload: Mapping[str, Any], row: TicketTask | None) -> set[int]:
    """PR numbers a push is about: its own keys, then its row's PR."""
    found = {
        _int(payload.get("pr_number")),
        _int(payload.get("pr")),
        pr_number_of(payload.get("pr_url")),
        pr_number_of(row_pr_url(row)) if row is not None else None,
    }
    return {number for number in found if number is not None}


def mark_hits(mark: Mark, client: str, ticket: str | None, prs: set[int]) -> bool:
    """Whether *mark* is about a push of *client* for *ticket* or one of *prs*.

    Always client-scoped: ticket ids and PR numbers repeat across repos.
    """
    if mark.client != client:
        return False
    if mark.ticket is not None:
        return mark.ticket == ticket
    return mark.pr in prs


def _peer_marks(
    payload: Mapping[str, Any],
    connection_id: str,
    connections: Sequence[Connection],
    rows: RowIndex,
) -> list[dict[str, Any]]:
    """Other connections' marks on this push's ticket or PR, as wire dicts."""
    client = _text(payload, "client")
    if client is None:
        return []
    ticket = _ticket_of(payload)
    prs = _pr_numbers(payload, rows.row(ticket) if ticket is not None else None)
    return [
        {
            "connection_id": peer.short_id,
            "ticket": mark.ticket,
            "pr": mark.pr,
            "marked_at": mark.marked_at.isoformat(),
        }
        for peer in connections
        if peer.connection_id != connection_id
        for mark in sorted(peer.marks, key=lambda m: m.marked_at)
        if mark_hits(mark, client, ticket, prs)
    ]


def _with_message(
    notification: dict[str, Any], message: dict[str, Any], *, title: str | None = None
) -> dict[str, Any]:
    shaped = {**notification, "message": json.dumps(message)}
    if title is not None:
        shaped["title"] = title
    return shaped


def _shape_digest(
    notification: dict[str, Any],
    message: dict[str, Any],
    scope: WatchScope,
    connection_id: str,
    connections: Sequence[Connection],
    rows: RowIndex,
) -> dict[str, Any] | None:
    entries = message.get("entries")
    if not isinstance(entries, list):
        return None
    kept: list[dict[str, Any]] = []
    annotated = False
    for entry in entries:
        if not isinstance(entry, dict) or not matches(scope, entry, rows):
            continue
        marks = _peer_marks(entry, connection_id, connections, rows)
        annotated = annotated or bool(marks)
        kept.append({**entry, "peer_marks": marks} if marks else entry)
    if not kept:
        return None
    if len(kept) == len(entries) and not annotated:
        return notification
    return _with_message(
        notification,
        {**message, "count": len(kept), "entries": kept},
        title=digest_title(len(kept)),
    )


def shape_record(
    notification: dict[str, Any],
    connection: Connection,
    connections: Sequence[Connection],
    store: DevQueueStore,
) -> dict[str, Any] | None:
    """The envelope *connection* is sent for *notification*, or None to skip it.

    A record with no peer mark and nothing filtered out is returned as is, so
    the push is byte-identical to the unfiltered one. May raise on a
    malformed record; the caller guards each record.
    """
    scope = scope_of(connection)
    if scope is None:
        return None
    message = json.loads(notification["message"])
    rows = RowIndex(store, scope.client)
    if message.get(_DIGEST_KEY) is True:
        return _shape_digest(
            notification, message, scope, connection.connection_id, connections, rows
        )
    if not matches(scope, message, rows):
        return None
    marks = _peer_marks(message, connection.connection_id, connections, rows)
    if not marks:
        return notification
    return _with_message(notification, {**message, "peer_marks": marks})


def _scopes_intersect(a: WatchScope, b: WatchScope, rows: RowIndex) -> bool:
    if a.everything or b.everything or a.lanes & b.lanes or a.tickets & b.tickets:
        return True
    return any(
        row is not None and row_in_scope(row, other)
        for scope, other in ((a, b), (b, a))
        for row in (rows.row(ticket) for ticket in scope.tickets)
    )


def _mark_in_scope(
    mark: Mark, scope: WatchScope, rows: RowIndex, store: DevQueueStore
) -> bool:
    # A mark keeps the client it was made in after a later subscribe.
    if mark.client != scope.client:
        return False
    if mark.ticket is not None:
        row = rows.row(mark.ticket)
        return mark.ticket in scope.tickets or (
            row is not None and row_in_scope(row, scope)
        )
    return any(
        pr_number_of(row_pr_url(row)) == mark.pr and row_in_scope(row, scope)
        for row in store.by_client(scope.client)
    )


def _marks_touch(
    marker: Connection,
    other: Connection,
    other_scope: WatchScope,
    rows: RowIndex,
    store: DevQueueStore,
) -> bool:
    """Whether a mark of *marker* falls in *other*'s scope or matches its marks."""
    for mark in marker.marks:
        if _mark_in_scope(mark, other_scope, rows, store):
            return True
        # Two marks kept from another client are no overlap in this one.
        if mark.client == other_scope.client and any(
            theirs.client == mark.client
            and theirs.ticket == mark.ticket
            and theirs.pr == mark.pr
            for theirs in other.marks
        ):
            return True
    return False


def overlaps(a: Connection, b: Connection, store: DevQueueStore) -> bool:
    """Whether two connections of the same client share scope or marks."""
    scope_a, scope_b = scope_of(a), scope_of(b)
    if scope_a is None or scope_b is None or scope_a.client != scope_b.client:
        return False
    rows = RowIndex(store, scope_a.client)
    return (
        _scopes_intersect(scope_a, scope_b, rows)
        or _marks_touch(a, b, scope_b, rows, store)
        or _marks_touch(b, a, scope_a, rows, store)
    )
