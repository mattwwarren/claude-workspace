"""In-memory cw-operator subscription registry (#3979).

One entry per live cw-operator proxy connection on the queue-events server,
keyed by the ``connection_id`` the proxy sends on ``GET /sse/operator/``. An
entry holds that connection's scope (one client, optionally narrowed to lanes
and tickets) and its advisory marks. Nothing here is persisted: a server
restart empties the registry, the proxies register again on reconnect, and
marks are lost (D-5).

Readers get frozen :class:`Connection` snapshots, so a caller never sees a
half-applied update. Each :meth:`SubscriptionRegistry.connect` hands back an
identity token, so a late teardown of an old connection cannot remove the
replacement that reconnected under the same id.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw.exceptions import CwError
from cw.models.subscription import Mark, SubscriptionView, short_id

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


class UnknownConnectionError(CwError):
    """No live registry entry has this connection id."""

    __slots__ = ()


class NoScopeError(CwError):
    """A mark needs a client, and this connection is subscribed to nothing."""

    __slots__ = ()


@dataclass(frozen=True)
class Connection:
    """A frozen snapshot of one registry entry.

    *registered* turns True once the first scope ``PUT`` for this connection
    has been answered (accepted or rejected); until then the operator route
    holds its records rather than shaping them against an empty scope.
    """

    connection_id: str
    token: int
    connected_at: datetime
    client: str | None = None
    lanes: frozenset[str] = frozenset()
    tickets: frozenset[str] = frozenset()
    marks: tuple[Mark, ...] = ()
    registered: bool = False

    @property
    def short_id(self) -> str:
        return short_id(self.connection_id)

    def view(self) -> SubscriptionView:
        """The wire view, with the 8-character id and marks by ``marked_at``."""
        return SubscriptionView(
            connection_id=self.short_id,
            client=self.client,
            lanes=sorted(self.lanes),
            tickets=sorted(self.tickets),
            marks=sorted(self.marks, key=lambda mark: mark.marked_at),
            connected_at=self.connected_at,
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _is_mark(
    mark: Mark, client: str | None, ticket: str | None, pr: int | None
) -> bool:
    """Client-scoped, because ticket ids and PR numbers repeat across repos."""
    return mark.client == client and mark.ticket == ticket and mark.pr == pr


class SubscriptionRegistry:
    """Thread-safe map of connection id to :class:`Connection`."""

    def __init__(self, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, Connection] = {}
        self._tokens = itertools.count(1)
        self._clock = clock

    def connect(self, connection_id: str) -> int:
        """Create (or replace) the entry with an empty scope; return its token."""
        with self._lock:
            token = next(self._tokens)
            self._entries[connection_id] = Connection(
                connection_id=connection_id,
                token=token,
                connected_at=self._clock(),
            )
            return token

    def disconnect(self, connection_id: str, token: int) -> Connection | None:
        """Remove the entry iff it still carries *token*; return what was removed."""
        with self._lock:
            entry = self._entries.get(connection_id)
            if entry is None or entry.token != token:
                return None
            del self._entries[connection_id]
            return entry

    def get(self, connection_id: str) -> Connection | None:
        with self._lock:
            return self._entries.get(connection_id)

    def snapshot(self) -> list[Connection]:
        """Every live entry, by ``(connected_at, connection_id)``."""
        with self._lock:
            entries = list(self._entries.values())
        return sorted(entries, key=lambda c: (c.connected_at, c.connection_id))

    def awaiting_registration(self, connection_id: str, token: int) -> bool:
        """True while the entry for *token* exists and no scope PUT was answered."""
        with self._lock:
            entry = self._entries.get(connection_id)
            return entry is not None and entry.token == token and not entry.registered

    def mark_registered(self, connection_id: str) -> Connection:
        """Record that a scope PUT was answered, leaving the scope as it is."""
        return self._update(connection_id, lambda e: replace(e, registered=True))

    def replace_scope(
        self,
        connection_id: str,
        *,
        client: str | None,
        lanes: Iterable[str],
        tickets: Iterable[str],
    ) -> Connection:
        """Replace the scope (marks are kept) and mark the entry registered."""
        lane_set = frozenset(lanes)
        ticket_set = frozenset(tickets)
        return self._update(
            connection_id,
            lambda entry: replace(
                entry,
                client=client,
                lanes=lane_set,
                tickets=ticket_set,
                registered=True,
            ),
        )

    def add_mark(
        self, connection_id: str, *, ticket: str | None, pr: int | None
    ) -> Connection:
        """Add a mark in the current scope's client; adding it twice is a no-op."""
        now = self._clock()

        def _add(entry: Connection) -> Connection:
            if entry.client is None:
                msg = "this session is subscribed to nothing; subscribe first"
                raise NoScopeError(msg)
            if any(_is_mark(mark, entry.client, ticket, pr) for mark in entry.marks):
                return entry
            mark = Mark(client=entry.client, ticket=ticket, pr=pr, marked_at=now)
            return replace(entry, marks=(*entry.marks, mark))

        return self._update(connection_id, _add)

    def remove_mark(
        self, connection_id: str, *, ticket: str | None, pr: int | None
    ) -> Connection:
        """Drop this connection's own mark in the current scope's client.

        Removing a mark it lacks there is a no-op.
        """
        return self._update(
            connection_id,
            lambda entry: replace(
                entry,
                marks=tuple(
                    m for m in entry.marks if not _is_mark(m, entry.client, ticket, pr)
                ),
            ),
        )

    def _update(
        self, connection_id: str, change: Callable[[Connection], Connection]
    ) -> Connection:
        with self._lock:
            entry = self._entries.get(connection_id)
            if entry is None:
                msg = f"no live connection {short_id(connection_id)!r}"
                raise UnknownConnectionError(msg)
            updated = change(entry)
            self._entries[connection_id] = updated
            return updated
