"""Tests for ``cw.subscription_matching``: push filtering, presence, overlap (#3979).

The matching rule is the ``cw orchestrate watch`` scope rule, generic over event
type (R3). Connections come from the real :class:`SubscriptionRegistry`; the
dev-queue snapshot is an in-memory :class:`DevQueueStore`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from cw.attention_watch import RowIndex
from cw.models import DEFAULT_LANE, DevQueueStore
from cw.subscription_matching import (
    digest_title,
    is_present,
    matches,
    overlaps,
    pr_number_of,
    row_pr_url,
    scope_of,
    shape_record,
)
from cw.subscription_registry import Connection, SubscriptionRegistry
from tests._ticket_view_helpers import ACME, ACME_TICKET, make_task

if TYPE_CHECKING:
    from collections.abc import Sequence

_FAST = "fast"
_A = "a" * 32
_B = "b" * 32
_C = "c" * 32
_PR_URL = "https://github.com/o/r/pull/42"
_OTHER = "other"


def _connect(
    registry: SubscriptionRegistry,
    connection_id: str,
    client: str | None = ACME,
    *,
    lanes: Sequence[str] = (),
    tickets: Sequence[str] = (),
) -> Connection:
    registry.connect(connection_id)
    return registry.replace_scope(
        connection_id, client=client, lanes=lanes, tickets=tickets
    )


def _mark(
    registry: SubscriptionRegistry,
    connection_id: str,
    *,
    ticket: str | None = None,
    pr: int | None = None,
) -> Connection:
    return registry.add_mark(connection_id, ticket=ticket, pr=pr)


def _get(registry: SubscriptionRegistry, connection_id: str) -> Connection:
    connection = registry.get(connection_id)
    assert connection is not None
    return connection


def _envelope(payload: dict[str, Any], **extra: object) -> dict[str, Any]:
    return {
        "notification_type": "cw-operator-event",
        "message": json.dumps(payload),
        "title": "a title",
        "offset": 3,
        **extra,
    }


def _digest(entries: list[Any]) -> dict[str, Any]:
    return _envelope(
        {
            "event": "session.needs_attention.digest",
            "digest": True,
            "count": len(entries),
            "created_at": "2026-01-01T00:00:00+00:00",
            "entries": entries,
        },
        title=digest_title(len(entries)),
    )


def _entry(ticket: str, client: str = ACME) -> dict[str, Any]:
    return {"ticket_id": ticket, "client": client, "breadcrumbs": ["look here"]}


def _queue() -> DevQueueStore:
    """ACM-1 in the fast lane with PR 42, ACM-2 in the default lane."""
    return DevQueueStore(
        tasks=[
            make_task(ticket_id=ACME_TICKET, lane=_FAST, pr_url=_PR_URL),
            make_task(ticket_id="ACM-2", lane=DEFAULT_LANE),
        ]
    )


def _delivered(
    envelope: dict[str, Any],
    connections: Sequence[Connection],
    store: DevQueueStore,
) -> list[str]:
    """Ids of the *connections* that are pushed *envelope*."""
    return [
        c.connection_id
        for c in connections
        if shape_record(envelope, c, connections, store) is not None
    ]


def _message(envelope: dict[str, Any] | None) -> dict[str, Any]:
    assert envelope is not None
    loaded: dict[str, Any] = json.loads(envelope["message"])
    return loaded


class TestUnknownEventTypes:
    def test_unknown_event_type_reaches_exactly_matching_connections(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B, lanes=[_FAST])
        _connect(registry, _C, lanes=[DEFAULT_LANE])
        connections = registry.snapshot()
        envelope = _envelope(
            {
                "event": "worker.question",
                "client": ACME,
                "ticket_id": ACME_TICKET,
                "lane": _FAST,
            }
        )

        assert _delivered(envelope, connections, DevQueueStore()) == [_A, _B]
        assert is_present(connections, client=ACME, lane=_FAST, ticket=ACME_TICKET)
        assert not is_present(
            [_get(registry, _C)], client=ACME, lane=_FAST, ticket=ACME_TICKET
        )

    def test_presence_ignores_connections_of_other_clients(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, _OTHER)

        assert not is_present(
            registry.snapshot(), client=ACME, lane=_FAST, ticket=ACME_TICKET
        )


class TestScopeRules:
    def test_lane_less_ticket_event_resolved_through_the_rows_lane(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[_FAST])
        _connect(registry, _B, lanes=[DEFAULT_LANE])
        envelope = _envelope(
            {"event": "session.timed_out", "client": ACME, "ticket_id": ACME_TICKET}
        )

        assert _delivered(envelope, registry.snapshot(), _queue()) == [_A]

    def test_tickets_only_scope(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, tickets=[ACME_TICKET])
        connections = registry.snapshot()
        wanted = _envelope(
            {
                "event": "x.y",
                "client": ACME,
                "ticket_id": ACME_TICKET,
                "lane": DEFAULT_LANE,
            }
        )
        other = _envelope(
            {"event": "x.y", "client": ACME, "ticket_id": "ACM-2", "lane": DEFAULT_LANE}
        )

        assert _delivered(wanted, connections, DevQueueStore()) == [_A]
        assert _delivered(other, connections, DevQueueStore()) == []

    def test_lanes_plus_tickets_is_a_union(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[_FAST], tickets=[ACME_TICKET])
        connections = registry.snapshot()

        def push(ticket: str, lane: str) -> list[str]:
            payload = {
                "event": "x.y",
                "client": ACME,
                "ticket_id": ticket,
                "lane": lane,
            }
            return _delivered(_envelope(payload), connections, DevQueueStore())

        assert push(ACME_TICKET, DEFAULT_LANE) == [_A]
        assert push("ACM-2", _FAST) == [_A]
        assert push("ACM-3", DEFAULT_LANE) == []

    def test_other_clients_event_is_dropped(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        envelope = _envelope({"event": "x.y", "client": _OTHER, "ticket_id": "O-1"})

        assert _delivered(envelope, registry.snapshot(), DevQueueStore()) == []

    def test_connection_without_a_client_gets_nothing(self) -> None:
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A, None)
        envelope = _envelope({"event": "x.y", "client": ACME, "ticket_id": "ACM-1"})

        assert scope_of(connection) is None
        assert shape_record(envelope, connection, [connection], DevQueueStore()) is None

    def test_client_less_page_is_dropped(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        envelope = _envelope(
            {"event": "session.needs_attention", "client": "", "ticket_id": None}
        )

        assert _delivered(envelope, registry.snapshot(), DevQueueStore()) == []

    def test_client_less_pr_registered_reaches_every_client_connection(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, ACME)
        _connect(registry, _B, _OTHER, lanes=[_FAST])
        _connect(registry, _C, None)
        envelope = _envelope({"event": "pr.registered", "pr_number": 42})

        assert _delivered(envelope, registry.snapshot(), DevQueueStore()) == [_A, _B]

    def test_outbox_event_naming_its_ticket_ticket_matches_a_ticket_scope(
        self,
    ) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, tickets=[ACME_TICKET])
        _connect(registry, _B, tickets=["ACM-2"])
        envelope = _envelope(
            {"event": "pr.merged", "client": ACME, "ticket": ACME_TICKET}
        )

        assert _delivered(envelope, registry.snapshot(), DevQueueStore()) == [_A]

    def test_queue_read_failure_does_not_cross_clients(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[_FAST])
        connection = _get(registry, _A)
        empty = DevQueueStore()
        foreign = _envelope({"event": "x.y", "client": _OTHER, "ticket_id": "ACM-9"})
        unknown_row = _envelope({"event": "x.y", "client": ACME, "ticket_id": "ACM-9"})

        assert shape_record(foreign, connection, [connection], empty) is None
        # Fails open inside the client: the lane of an unknown row is unknowable.
        assert shape_record(unknown_row, connection, [connection], empty) is unknown_row


class TestDigest:
    def test_entries_are_filtered_to_scope_and_recounted(self) -> None:
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A, lanes=[_FAST])
        envelope = _digest(
            [_entry(ACME_TICKET), _entry("ACM-2"), _entry("O-1", _OTHER)]
        )

        shaped = shape_record(envelope, connection, [connection], _queue())

        assert shaped is not None
        message = _message(shaped)
        assert message["entries"] == [_entry(ACME_TICKET)]
        assert message["count"] == 1
        assert message["digest"] is True
        assert message["event"] == "session.needs_attention.digest"
        assert message["created_at"] == "2026-01-01T00:00:00+00:00"
        assert shaped["title"] == digest_title(1)
        assert shaped["offset"] == 3
        assert shaped["notification_type"] == "cw-operator-event"
        # The input envelope is never mutated.
        assert _message(envelope)["count"] == 3

    def test_digest_with_no_matching_entry_is_skipped(self) -> None:
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A, lanes=[_FAST])
        envelope = _digest([_entry("ACM-2")])

        assert shape_record(envelope, connection, [connection], _queue()) is None

    def test_digest_fully_in_scope_with_no_peer_marks_is_unchanged(self) -> None:
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)
        envelope = _digest([_entry(ACME_TICKET), _entry("ACM-2")])

        shaped = shape_record(envelope, connection, [connection], _queue())

        assert shaped is envelope

    def test_entry_with_a_peer_mark_is_annotated(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B)
        _mark(registry, _B, ticket=ACME_TICKET)
        connections = registry.snapshot()
        envelope = _digest([_entry(ACME_TICKET), _entry("ACM-2")])

        shaped = shape_record(envelope, connections[0], connections, _queue())

        message = _message(shaped)
        assert message["count"] == 2
        first, second = message["entries"]
        assert [m["connection_id"] for m in first["peer_marks"]] == [_B[:8]]
        assert "peer_marks" not in second

    def test_malformed_digest_entries_are_skipped(self) -> None:
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)
        envelope = _digest(["junk", _entry(ACME_TICKET)])

        shaped = shape_record(envelope, connection, [connection], _queue())

        assert _message(shaped)["entries"] == [_entry(ACME_TICKET)]
        assert _message(shaped)["count"] == 1

    def test_digest_without_an_entries_list_is_skipped(self) -> None:
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)
        envelope = _envelope({"event": "x.digest", "digest": True, "entries": "no"})

        assert shape_record(envelope, connection, [connection], _queue()) is None

    def test_digest_title_text(self) -> None:
        assert digest_title(3) == "Operator: 3 ticket(s) awaiting operator attention"


class TestPeerMarks:
    def test_ticket_mark_of_another_connection_is_attached(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B)
        peer = _mark(registry, _B, ticket=ACME_TICKET)
        connections = registry.snapshot()
        payload = {
            "event": "session.needs_attention",
            "client": ACME,
            "ticket_id": ACME_TICKET,
            "lane": _FAST,
        }
        envelope = _envelope(payload)

        shaped = shape_record(envelope, connections[0], connections, _queue())

        assert shaped is not None
        assert _message(shaped) == {
            **payload,
            "peer_marks": [
                {
                    "connection_id": _B[:8],
                    "ticket": ACME_TICKET,
                    "pr": None,
                    "marked_at": peer.marks[0].marked_at.isoformat(),
                }
            ],
        }
        assert len(_message(shaped)["peer_marks"][0]["connection_id"]) == 8
        assert shaped["title"] == envelope["title"]
        assert shaped["offset"] == 3

    def test_pr_mark_matches_through_the_rows_pr_url(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B)
        _mark(registry, _B, pr=42)
        connections = registry.snapshot()
        envelope = _envelope(
            {"event": "session.needs_attention", "client": ACME, "ticket_id": "ACM-1"}
        )

        shaped = shape_record(envelope, connections[0], connections, _queue())

        marks = _message(shaped)["peer_marks"]
        assert [(m["connection_id"], m["ticket"], m["pr"]) for m in marks] == [
            (_B[:8], None, 42)
        ]

    def test_own_mark_never_appears(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _mark(registry, _A, ticket=ACME_TICKET)
        connections = registry.snapshot()
        envelope = _envelope(
            {"event": "x.y", "client": ACME, "ticket_id": ACME_TICKET, "lane": _FAST}
        )

        assert shape_record(envelope, connections[0], connections, _queue()) is envelope

    def test_mark_of_another_client_with_the_same_pr_number_does_not_appear(
        self,
    ) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B, _OTHER)
        _mark(registry, _B, pr=42)
        _mark(registry, _B, ticket=ACME_TICKET)
        connections = registry.snapshot()
        envelope = _envelope(
            {"event": "x.y", "client": ACME, "ticket_id": ACME_TICKET, "lane": _FAST}
        )

        assert shape_record(envelope, connections[0], connections, _queue()) is envelope

    def test_client_less_pr_registered_gets_no_peer_marks(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B)
        _mark(registry, _B, pr=42)
        connections = registry.snapshot()
        envelope = _envelope({"event": "pr.registered", "pr_number": 42})

        shaped = shape_record(envelope, connections[0], connections, _queue())

        assert shaped is envelope
        assert "peer_marks" not in _message(shaped)

    def test_record_with_no_peer_mark_is_returned_unchanged(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B)
        _mark(registry, _B, ticket="ACM-2")
        connections = registry.snapshot()
        envelope = _envelope(
            {"event": "x.y", "client": ACME, "ticket_id": ACME_TICKET, "lane": _FAST}
        )

        shaped = shape_record(envelope, connections[0], connections, _queue())

        assert shaped == envelope
        assert shaped is not None
        assert shaped["message"] == envelope["message"]


class TestOverlaps:
    def test_whole_client_overlaps_a_lane_of_the_same_client(self) -> None:
        registry = SubscriptionRegistry()
        whole = _connect(registry, _A)
        lane = _connect(registry, _B, lanes=[_FAST])

        assert overlaps(whole, lane, DevQueueStore())
        assert overlaps(lane, whole, DevQueueStore())

    def test_disjoint_lanes_do_not_overlap(self) -> None:
        registry = SubscriptionRegistry()
        a = _connect(registry, _A, lanes=[_FAST])
        b = _connect(registry, _B, lanes=[DEFAULT_LANE])

        assert not overlaps(a, b, DevQueueStore())

    def test_mark_kept_from_another_client_does_not_overlap(self) -> None:
        # Both clients have the ticket, and the acme row sits in b's lane, so
        # only the mark's client keeps it out of b's scope.
        store = DevQueueStore(
            tasks=[
                make_task(ticket_id=ACME_TICKET, client=_OTHER, lane=_FAST),
                make_task(ticket_id=ACME_TICKET, client=ACME, lane=_FAST),
            ]
        )
        registry = SubscriptionRegistry()
        _connect(registry, _A, client=_OTHER, lanes=[_FAST])
        _mark(registry, _A, ticket=ACME_TICKET)
        # Re-subscribed to acme: the mark keeps its client, "other".
        a = registry.replace_scope(_A, client=ACME, lanes=[DEFAULT_LANE], tickets=())
        b = _connect(registry, _B, lanes=[_FAST])

        assert not overlaps(a, b, store)
        assert not overlaps(b, a, store)

    def test_same_ticket_marked_under_different_clients_does_not_overlap(
        self,
    ) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[DEFAULT_LANE])
        _mark(registry, _A, ticket="ZZ-9")
        _connect(registry, _B, _OTHER)
        _mark(registry, _B, ticket="ZZ-9")
        b = registry.replace_scope(_B, client=ACME, lanes=[_FAST], tickets=())
        a = _get(registry, _A)

        assert not overlaps(a, b, DevQueueStore())
        assert not overlaps(b, a, DevQueueStore())

    def test_marks_both_kept_from_another_client_do_not_overlap(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, _OTHER)
        _connect(registry, _B, _OTHER)
        _mark(registry, _A, ticket="ZZ-9")
        _mark(registry, _B, ticket="ZZ-9")
        a = registry.replace_scope(_A, client=ACME, lanes=[DEFAULT_LANE], tickets=())
        b = registry.replace_scope(_B, client=ACME, lanes=[_FAST], tickets=())

        assert not overlaps(a, b, DevQueueStore())

    def test_shared_ticket_overlaps(self) -> None:
        registry = SubscriptionRegistry()
        a = _connect(registry, _A, tickets=[ACME_TICKET])
        b = _connect(registry, _B, tickets=[ACME_TICKET])

        assert overlaps(a, b, DevQueueStore())

    def test_ticket_whose_row_sits_in_the_others_lane_overlaps(self) -> None:
        registry = SubscriptionRegistry()
        ticket = _connect(registry, _A, tickets=[ACME_TICKET])
        fast = _connect(registry, _B, lanes=[_FAST])
        default = _connect(registry, _C, lanes=[DEFAULT_LANE])

        assert overlaps(ticket, fast, _queue())
        assert overlaps(fast, ticket, _queue())
        assert not overlaps(ticket, default, _queue())

    def test_different_clients_never_overlap(self) -> None:
        registry = SubscriptionRegistry()
        a = _connect(registry, _A, ACME, tickets=[ACME_TICKET])
        b = _connect(registry, _B, _OTHER, tickets=[ACME_TICKET])
        nothing = _connect(registry, _C, None)

        assert not overlaps(a, b, DevQueueStore())
        assert not overlaps(a, nothing, DevQueueStore())

    def test_pr_mark_outside_the_markers_lane_but_inside_the_others(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[DEFAULT_LANE])
        _connect(registry, _B, lanes=[_FAST])
        marker = _mark(registry, _A, pr=42)
        other = _get(registry, _B)

        assert overlaps(marker, other, _queue())
        assert overlaps(other, marker, _queue())

    def test_ticket_mark_inside_the_others_lane_overlaps(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[DEFAULT_LANE])
        _connect(registry, _B, lanes=[_FAST])
        marker = _mark(registry, _A, ticket=ACME_TICKET)

        assert overlaps(marker, _get(registry, _B), _queue())

    def test_unrelated_mark_does_not_overlap(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[DEFAULT_LANE])
        _connect(registry, _B, lanes=[_FAST])
        marker = _mark(registry, _A, pr=99)

        assert not overlaps(marker, _get(registry, _B), _queue())

    def test_the_same_mark_on_both_sides_overlaps(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[DEFAULT_LANE])
        _connect(registry, _B, lanes=[_FAST])
        _mark(registry, _A, ticket="ZZ-9")
        _mark(registry, _B, ticket="ZZ-9")

        assert overlaps(_get(registry, _A), _get(registry, _B), DevQueueStore())


class TestMatches:
    def test_no_scope_matches_nothing(self) -> None:
        payload = {"event": "pr.registered", "client": ACME}

        assert not matches(None, payload, RowIndex(DevQueueStore(), ACME))


class TestPrHelpers:
    def test_row_pr_url_prefers_pr_url_then_the_adopted_pr(self) -> None:
        own = make_task(pr_url=_PR_URL, adopted_pr_url="https://github.com/o/r/pull/7")
        adopted = make_task(adopted_pr_url="https://github.com/o/r/pull/7")

        assert row_pr_url(own) == _PR_URL
        assert row_pr_url(adopted) == "https://github.com/o/r/pull/7"
        assert row_pr_url(make_task()) is None

    def test_pr_number_of(self) -> None:
        assert pr_number_of(_PR_URL) == 42
        assert pr_number_of(None) is None
        assert pr_number_of("") is None
        assert pr_number_of("not a pull request") is None
        assert pr_number_of(42) is None
