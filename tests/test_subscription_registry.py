"""Tests for ``cw.subscription_registry``: entries, tokens, scope and marks (#3979)."""

from __future__ import annotations

import dataclasses
import itertools
from datetime import UTC, datetime, timedelta

import pytest

from cw.subscription_registry import (
    NoScopeError,
    SubscriptionRegistry,
    UnknownConnectionError,
)

_ID_A = "a" * 32
_ID_B = "b" * 32
_T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _make_registry() -> SubscriptionRegistry:
    """A registry whose clock ticks one minute per reading, starting at ``_T0``."""
    ticks = itertools.count()
    return SubscriptionRegistry(clock=lambda: _T0 + timedelta(minutes=next(ticks)))


@pytest.fixture
def registry() -> SubscriptionRegistry:
    return _make_registry()


def _subscribe(registry: SubscriptionRegistry, connection_id: str = _ID_A) -> None:
    registry.replace_scope(connection_id, client="acme", lanes=[], tickets=[])


class TestConnect:
    def test_creates_entry_with_empty_scope(
        self, registry: SubscriptionRegistry
    ) -> None:
        token = registry.connect(_ID_A)

        entry = registry.get(_ID_A)
        assert isinstance(token, int)
        assert entry is not None
        assert entry.token == token
        assert entry.client is None
        assert entry.lanes == frozenset()
        assert entry.tickets == frozenset()
        assert entry.marks == ()
        assert entry.registered is False
        assert entry.connected_at == _T0

    def test_reconnect_replaces_entry_with_new_token(
        self, registry: SubscriptionRegistry
    ) -> None:
        first = registry.connect(_ID_A)
        _subscribe(registry)
        second = registry.connect(_ID_A)

        entry = registry.get(_ID_A)
        assert second != first
        assert entry is not None
        assert entry.token == second
        assert entry.client is None
        assert entry.registered is False
        assert len(registry.snapshot()) == 1


class TestScope:
    def test_replace_scope_sets_scope_and_registers(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)

        entry = registry.replace_scope(
            _ID_A, client="acme", lanes=["fast", "slow"], tickets=["1", "2"]
        )

        assert entry.client == "acme"
        assert entry.lanes == frozenset({"fast", "slow"})
        assert entry.tickets == frozenset({"1", "2"})
        assert entry.registered is True

    def test_replace_scope_replaces_rather_than_adds(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)
        registry.replace_scope(_ID_A, client="acme", lanes=["fast"], tickets=["1"])

        entry = registry.replace_scope(_ID_A, client="beta", lanes=["slow"], tickets=[])

        assert entry.client == "beta"
        assert entry.lanes == frozenset({"slow"})
        assert entry.tickets == frozenset()

    def test_mark_registered_keeps_scope(self, registry: SubscriptionRegistry) -> None:
        registry.connect(_ID_A)
        registry.replace_scope(_ID_A, client="acme", lanes=["fast"], tickets=["1"])
        registry.connect(_ID_B)

        entry = registry.mark_registered(_ID_B)
        assert entry.registered is True
        assert entry.client is None

        kept = registry.mark_registered(_ID_A)
        assert kept.client == "acme"
        assert kept.lanes == frozenset({"fast"})
        assert kept.tickets == frozenset({"1"})


class TestAwaitingRegistration:
    def test_true_after_connect(self, registry: SubscriptionRegistry) -> None:
        token = registry.connect(_ID_A)
        assert registry.awaiting_registration(_ID_A, token) is True

    def test_false_after_mark_registered(self, registry: SubscriptionRegistry) -> None:
        token = registry.connect(_ID_A)
        registry.mark_registered(_ID_A)
        assert registry.awaiting_registration(_ID_A, token) is False

    def test_false_after_replace_scope(self, registry: SubscriptionRegistry) -> None:
        token = registry.connect(_ID_A)
        _subscribe(registry)
        assert registry.awaiting_registration(_ID_A, token) is False

    def test_false_for_wrong_token(self, registry: SubscriptionRegistry) -> None:
        token = registry.connect(_ID_A)
        assert registry.awaiting_registration(_ID_A, token + 1) is False

    def test_false_for_unknown_id(self, registry: SubscriptionRegistry) -> None:
        assert registry.awaiting_registration(_ID_A, 1) is False


class TestMarks:
    def test_add_mark_without_scope_raises(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)
        with pytest.raises(NoScopeError, match="subscribe first"):
            registry.add_mark(_ID_A, ticket="1", pr=None)
        entry = registry.get(_ID_A)
        assert entry is not None
        assert entry.marks == ()

    def test_add_mark_uses_client_and_clock(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)  # clock reading 0
        _subscribe(registry)

        entry = registry.add_mark(_ID_A, ticket="12", pr=None)  # clock reading 1

        assert len(entry.marks) == 1
        mark = entry.marks[0]
        assert mark.client == "acme"
        assert mark.ticket == "12"
        assert mark.pr is None
        assert mark.marked_at == _T0 + timedelta(minutes=1)

    def test_adding_same_ticket_twice_is_a_noop(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)
        _subscribe(registry)
        first = registry.add_mark(_ID_A, ticket="12", pr=None)

        second = registry.add_mark(_ID_A, ticket="12", pr=None)

        assert second.marks == first.marks
        assert len(second.marks) == 1

    def test_ticket_and_pr_marks_coexist(self, registry: SubscriptionRegistry) -> None:
        registry.connect(_ID_A)
        _subscribe(registry)
        registry.add_mark(_ID_A, ticket="12", pr=None)

        entry = registry.add_mark(_ID_A, ticket=None, pr=34)

        assert [(m.ticket, m.pr) for m in entry.marks] == [("12", None), (None, 34)]

    def test_marks_survive_replace_scope_to_another_client(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)
        _subscribe(registry)
        registry.add_mark(_ID_A, ticket="12", pr=None)

        entry = registry.replace_scope(_ID_A, client="beta", lanes=[], tickets=[])

        assert entry.client == "beta"
        assert [(m.client, m.ticket) for m in entry.marks] == [("acme", "12")]

    def test_remove_mark_drops_own_mark(self, registry: SubscriptionRegistry) -> None:
        registry.connect(_ID_A)
        _subscribe(registry)
        registry.add_mark(_ID_A, ticket="12", pr=None)
        registry.add_mark(_ID_A, ticket=None, pr=34)

        entry = registry.remove_mark(_ID_A, ticket="12", pr=None)

        assert [(m.ticket, m.pr) for m in entry.marks] == [(None, 34)]

    def test_remove_mark_leaves_the_same_number_in_another_client(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)
        _subscribe(registry)
        registry.add_mark(_ID_A, ticket=None, pr=12)
        registry.replace_scope(_ID_A, client="beta", lanes=[], tickets=[])
        registry.add_mark(_ID_A, ticket=None, pr=12)

        entry = registry.remove_mark(_ID_A, ticket=None, pr=12)

        assert [(m.client, m.pr) for m in entry.marks] == [("acme", 12)]

    def test_remove_mark_not_held_is_a_noop(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)
        _subscribe(registry)
        before = registry.add_mark(_ID_A, ticket="12", pr=None)

        after = registry.remove_mark(_ID_A, ticket="99", pr=None)

        assert after.marks == before.marks


class TestUnknownConnection:
    def test_updates_raise(self, registry: SubscriptionRegistry) -> None:
        with pytest.raises(UnknownConnectionError, match="aaaaaaaa"):
            registry.replace_scope(_ID_A, client="acme", lanes=[], tickets=[])
        with pytest.raises(UnknownConnectionError):
            registry.add_mark(_ID_A, ticket="1", pr=None)
        with pytest.raises(UnknownConnectionError):
            registry.remove_mark(_ID_A, ticket="1", pr=None)
        with pytest.raises(UnknownConnectionError):
            registry.mark_registered(_ID_A)

    def test_get_returns_none(self, registry: SubscriptionRegistry) -> None:
        assert registry.get(_ID_A) is None


class TestDisconnect:
    def test_stale_token_leaves_replacement(
        self, registry: SubscriptionRegistry
    ) -> None:
        stale = registry.connect(_ID_A)
        fresh = registry.connect(_ID_A)

        assert registry.disconnect(_ID_A, stale) is None

        entry = registry.get(_ID_A)
        assert entry is not None
        assert entry.token == fresh

    def test_right_token_returns_removed_connection_with_marks(
        self, registry: SubscriptionRegistry
    ) -> None:
        token = registry.connect(_ID_A)
        _subscribe(registry)
        registry.add_mark(_ID_A, ticket="12", pr=None)

        removed = registry.disconnect(_ID_A, token)

        assert removed is not None
        assert removed.connection_id == _ID_A
        assert [m.ticket for m in removed.marks] == ["12"]
        assert registry.get(_ID_A) is None

    def test_unknown_id_returns_none(self, registry: SubscriptionRegistry) -> None:
        assert registry.disconnect(_ID_A, 1) is None


class TestSnapshot:
    def test_orders_by_connected_at_then_connection_id(self) -> None:
        fixed = _T0
        registry = SubscriptionRegistry(clock=lambda: fixed)
        registry.connect(_ID_B)
        registry.connect(_ID_A)
        registry.connect("c" * 32)

        assert [c.connection_id for c in registry.snapshot()] == [
            _ID_A,
            _ID_B,
            "c" * 32,
        ]

    def test_earlier_connection_sorts_first_regardless_of_id(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_B)
        registry.connect(_ID_A)

        assert [c.connection_id for c in registry.snapshot()] == [_ID_B, _ID_A]

    def test_connection_is_frozen(self, registry: SubscriptionRegistry) -> None:
        registry.connect(_ID_A)
        entry = registry.get(_ID_A)
        assert entry is not None
        attribute = "client"
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(entry, attribute, "acme")

    def test_snapshot_does_not_change_after_update(
        self, registry: SubscriptionRegistry
    ) -> None:
        registry.connect(_ID_A)
        before = registry.snapshot()[0]

        _subscribe(registry)
        registry.add_mark(_ID_A, ticket="1", pr=None)

        assert before.client is None
        assert before.registered is False
        assert before.marks == ()
        assert registry.snapshot()[0].client == "acme"


class TestView:
    def test_view_uses_short_id_and_sorts_lanes_tickets_and_marks(self) -> None:
        # Clock readings: connect 0, add_mark("9") 1, add_mark("3") 2.
        registry = _make_registry()
        registry.connect(_ID_A)
        registry.replace_scope(
            _ID_A, client="acme", lanes=["slow", "fast"], tickets=["9", "10", "3"]
        )
        registry.add_mark(_ID_A, ticket="9", pr=None)
        entry = registry.add_mark(_ID_A, ticket="3", pr=None)

        view = entry.view()

        assert view.connection_id == "a" * 8
        assert entry.short_id == "a" * 8
        assert view.client == "acme"
        assert view.lanes == ["fast", "slow"]
        assert view.tickets == ["10", "3", "9"]
        assert [m.ticket for m in view.marks] == ["9", "3"]
        assert view.marks[0].marked_at < view.marks[1].marked_at
        assert view.connected_at == _T0

    def test_view_sorts_marks_by_marked_at_not_insertion(self) -> None:
        registry = _make_registry()
        registry.connect(_ID_A)
        _subscribe(registry)
        registry.add_mark(_ID_A, ticket="1", pr=None)
        entry = registry.add_mark(_ID_A, ticket="2", pr=None)
        newest_first = dataclasses.replace(entry, marks=tuple(reversed(entry.marks)))

        assert [m.ticket for m in newest_first.view().marks] == ["1", "2"]
