"""Tests for ``cw.operator_status``: the cw-operator ``status`` rows (#3979).

Parked rows come from the dev queue's parked statuses; stuck rows are PENDING
rows held by a paused lane, driven through the real ``scan_pending`` with the
circuit-breaker lane pause the attention-stream tests use.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, load_dev_queue
from cw.dev_queue.dispositions import HOLD_DISPOSITIONS
from cw.exceptions import CwError
from cw.models import DEFAULT_LANE, DevQueueStore, QueueItemStatus
from cw.models.subscription import RowState
from cw.operator_status import build_status_rows, build_status_view
from cw.subscription_registry import Connection, SubscriptionRegistry
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    install_acme_client,
    make_blocked,
    make_task,
    seed_queue,
    write_stuck_lane,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_FAST = "fast"
_A = "a" * 32
_B = "b" * 32
_C = "c" * 32
_PR_URL = "https://github.com/o/r/pull/42"
_ADOPTED_URL = "https://github.com/o/r/pull/7"
_STUCK_CODE = "lane_circuit_paused"


@pytest.fixture(autouse=True)
def _acme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_acme_client(tmp_path, monkeypatch, lanes=(DEFAULT_LANE, _FAST))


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


def _get(registry: SubscriptionRegistry, connection_id: str) -> Connection:
    connection = registry.get(connection_id)
    assert connection is not None
    return connection


class TestParkedRows:
    def test_parked_row_fields(self) -> None:
        seed_queue(
            [
                make_blocked(
                    lane=_FAST,
                    blocked_reason="needs a human",
                    disposition="some_future_park",
                    pr_url=_PR_URL,
                    adopted_pr_url=_ADOPTED_URL,
                )
            ]
        )
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)

        (row,) = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert row.ticket_id == ACME_TICKET
        assert row.client == ACME
        assert row.lane == _FAST
        assert row.state == RowState.PARKED
        assert row.status == QueueItemStatus.BLOCKED_ON_USER
        assert row.disposition == "some_future_park"
        assert row.held is False
        assert row.code is None
        assert row.reason == "needs a human"
        assert row.next_command is not None
        assert ACME_TICKET in row.next_command
        assert row.pr_url == _PR_URL
        assert row.marked_by == []

    def test_pr_url_falls_back_to_the_adopted_pr(self) -> None:
        seed_queue([make_blocked(adopted_pr_url=_ADOPTED_URL)])
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)

        (row,) = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert row.pr_url == _ADOPTED_URL

    def test_hold_disposition_is_held(self) -> None:
        assert AWAITING_OPERATOR_DISPOSITION in HOLD_DISPOSITIONS
        seed_queue([make_blocked(disposition=AWAITING_OPERATOR_DISPOSITION)])
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)

        (row,) = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert row.held is True
        assert row.disposition == AWAITING_OPERATOR_DISPOSITION

    def test_awaiting_operator_signoff_is_listed_as_parked(self) -> None:
        seed_queue([make_task(status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF)])
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)

        (row,) = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert row.state == RowState.PARKED
        assert row.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF


class TestStuckRows:
    def test_pending_row_in_a_paused_lane_is_stuck(self) -> None:
        seed_queue(
            [
                make_task(
                    status=QueueItemStatus.PENDING, lane=DEFAULT_LANE, pr_url=_PR_URL
                )
            ]
        )
        write_stuck_lane()
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B)
        registry.add_mark(_B, ticket=None, pr=42)

        (row,) = build_status_rows(
            _get(registry, _A),
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert row.ticket_id == ACME_TICKET
        assert row.client == ACME
        assert row.lane == DEFAULT_LANE
        assert row.disposition is None
        assert row.marked_by == [_B[:8]]
        assert row.state == RowState.STUCK
        assert row.status == QueueItemStatus.PENDING
        assert row.held is False
        assert row.code == _STUCK_CODE
        assert row.reason == (
            "lane default circuit breaker tripped (spawn_errors);"
            " no auto-resume is scheduled"
        )
        assert row.next_command == f"cw lane resume {ACME} default"
        assert row.pr_url == _PR_URL


class TestExclusions:
    def test_running_completed_self_clearing_and_out_of_scope_rows_are_omitted(
        self,
    ) -> None:
        seed_queue(
            [
                make_task(ticket_id="ACM-1", status=QueueItemStatus.RUNNING),
                make_task(ticket_id="ACM-2", status=QueueItemStatus.COMPLETED),
                # PENDING in an unpaused lane: nothing holds it, it clears itself.
                make_task(
                    ticket_id="ACM-3", status=QueueItemStatus.PENDING, lane=_FAST
                ),
                # Parked, but in a lane the connection does not watch.
                make_blocked(ticket_id="ACM-4", lane=DEFAULT_LANE),
                make_blocked(ticket_id="ACM-5", lane=_FAST),
            ]
        )
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A, lanes=[_FAST])

        rows = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert [r.ticket_id for r in rows] == ["ACM-5"]

    def test_connection_without_a_client_has_no_rows(self) -> None:
        seed_queue([make_blocked()])
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A, None)

        assert (
            build_status_rows(
                connection,
                load_dev_queue(),
                registry.snapshot(),
                now=datetime.now(UTC),
            )
            == []
        )

    def test_other_clients_rows_are_omitted(self) -> None:
        seed_queue([make_blocked(client="other")])
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)

        assert (
            build_status_rows(
                connection,
                load_dev_queue(),
                registry.snapshot(),
                now=datetime.now(UTC),
            )
            == []
        )


class TestResolverFailure:
    def test_next_command_failure_yields_none_and_a_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def boom(*_args: object, **_kwargs: object) -> str:
            msg = "state unreadable"
            raise CwError(msg)

        monkeypatch.setattr("cw.operator_status.next_command_for_row", boom)
        seed_queue([make_blocked()])
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)

        with caplog.at_level(logging.WARNING, logger="cw.operator_status"):
            (row,) = build_status_rows(
                connection,
                load_dev_queue(),
                registry.snapshot(),
                now=datetime.now(UTC),
            )

        assert row.next_command is None
        assert row.state == RowState.PARKED
        warnings = [
            r
            for r in caplog.records
            if r.name == "cw.operator_status" and r.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert ACME_TICKET in warnings[0].getMessage()


class TestOrdering:
    def test_parked_before_stuck_each_by_lane_then_ticket(self) -> None:
        seed_queue(
            [
                make_blocked(ticket_id="ACM-9", lane=_FAST),
                make_blocked(ticket_id="ACM-3", lane=DEFAULT_LANE),
                make_blocked(ticket_id="ACM-2", lane=DEFAULT_LANE),
                make_task(
                    ticket_id="ACM-5",
                    status=QueueItemStatus.PENDING,
                    lane=DEFAULT_LANE,
                ),
                make_task(
                    ticket_id="ACM-4",
                    status=QueueItemStatus.PENDING,
                    lane=DEFAULT_LANE,
                ),
            ]
        )
        write_stuck_lane()
        registry = SubscriptionRegistry()
        connection = _connect(registry, _A)

        rows = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert [(r.state, r.lane, r.ticket_id) for r in rows] == [
            (RowState.PARKED, DEFAULT_LANE, "ACM-2"),
            (RowState.PARKED, DEFAULT_LANE, "ACM-3"),
            (RowState.PARKED, _FAST, "ACM-9"),
            (RowState.STUCK, DEFAULT_LANE, "ACM-4"),
            (RowState.STUCK, DEFAULT_LANE, "ACM-5"),
        ]


class TestMarkedBy:
    def test_lists_other_connections_whose_marks_hit_the_row(self) -> None:
        seed_queue(
            [
                make_blocked(ticket_id="ACM-1", pr_url=_PR_URL),
                make_blocked(ticket_id="ACM-2"),
                make_blocked(ticket_id="ACM-3"),
            ]
        )
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B)
        _connect(registry, _C, "other")
        registry.add_mark(_A, ticket="ACM-2", pr=None)
        registry.add_mark(_B, ticket=None, pr=42)
        registry.add_mark(_C, ticket="ACM-3", pr=None)
        connection = _get(registry, _A)

        rows = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        by_ticket = {r.ticket_id: r.marked_by for r in rows}
        # B marks PR 42 (ACM-1's PR); A's own mark on ACM-2 is excluded and
        # C's mark on ACM-3 belongs to another client.
        assert by_ticket == {"ACM-1": [_B[:8]], "ACM-2": [], "ACM-3": []}

    def test_marked_by_is_ordered_by_connection_time(self) -> None:
        seed_queue([make_blocked()])
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _C)
        _connect(registry, _B)
        registry.add_mark(_C, ticket=ACME_TICKET, pr=None)
        registry.add_mark(_B, ticket=ACME_TICKET, pr=None)
        connection = _get(registry, _A)

        (row,) = build_status_rows(
            connection,
            load_dev_queue(),
            registry.snapshot(),
            now=datetime.now(UTC),
        )

        assert row.marked_by == [_C[:8], _B[:8]]


class TestStatusView:
    def test_subscription_is_short_and_peers_are_overlapping_others_only(self) -> None:
        store = DevQueueStore(
            tasks=[
                make_task(ticket_id="ACM-1", lane=_FAST),
                make_task(ticket_id="ACM-2", lane=DEFAULT_LANE),
            ]
        )
        registry = SubscriptionRegistry()
        _connect(registry, _A, lanes=[_FAST])
        _connect(registry, _B)  # whole client: overlaps A
        _connect(registry, _C, lanes=[DEFAULT_LANE])  # disjoint from A
        connections = registry.snapshot()

        view = build_status_view(
            connections[0], connections, store, now=datetime.now(UTC)
        )

        assert len(view.subscription.connection_id) == 8
        assert view.subscription.connection_id == _A[:8]
        assert view.subscription.lanes == [_FAST]
        assert [p.connection_id for p in view.peers] == [_B[:8]]
        assert view.rows == []
        assert view.note is None

    def test_peer_view_hides_marks_made_under_another_client(self) -> None:
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        _connect(registry, _B, "other")
        registry.add_mark(_B, ticket="OTH-1", pr=None)
        registry.replace_scope(_B, client=ACME, lanes=(), tickets=())
        registry.add_mark(_B, ticket="ACM-2", pr=None)
        connections = registry.snapshot()

        view = build_status_view(
            connections[0], connections, DevQueueStore(), now=datetime.now(UTC)
        )

        (peer,) = view.peers
        assert [(m.client, m.ticket) for m in peer.marks] == [(ACME, "ACM-2")]

    def test_view_carries_the_connections_rows(self) -> None:
        seed_queue([make_blocked()])
        registry = SubscriptionRegistry()
        _connect(registry, _A)
        connections = registry.snapshot()

        view = build_status_view(
            connections[0], connections, load_dev_queue(), now=datetime.now(UTC)
        )

        assert [r.ticket_id for r in view.rows] == [ACME_TICKET]
        assert view.peers == []
