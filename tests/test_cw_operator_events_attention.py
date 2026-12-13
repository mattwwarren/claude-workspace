"""The operator channel forwards what ``cw orchestrate watch`` pages on (#3976).

Bridge-level tests of ``poll_and_forward_operator_channel``: the watched event
types are in the default forward set and reach the channel, repeats are
suppressed by the watch's own latch, watched pushes carry the row's
``next_command``, and a 30 s stuck scan pushes an ephemeral
``task.pending_stuck``. Unit tests of the glue module are in
``tests/test_operator_attention.py``.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import freezegun
import pytest

from cw.attention_watch import SURFACED_LIVENESS, Latch
from cw.cw_operator_events import (
    _LIVENESS_BUCKET_ORDER,
    _OPERATOR_BRIDGE_CONSUMER,
    poll_and_forward_operator_channel,
    subscribe,
    unsubscribe,
)
from cw.events import load_cursor, prune_events, record_event
from cw.events_follow import load_cursor_record, save_cursor_record
from cw.models import (
    DEFAULT_LANE,
    LivenessBucket,
    OperatorChannelForward,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
    QueueItemStatus,
)
from cw.models.enums import WATCHED_TYPES
from cw.operator_attention import wait_for_stuck_scan
from cw.stuck_pending import scan_pending
from tests._event_bus_helpers import drain
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    install_acme_client,
    make_task,
    seed_queue,
    write_stuck_lane,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.usefixtures("tmp_events_dir", "operator_channel_state")

_NA = OrchestratorEventType.SESSION_NEEDS_ATTENTION
_STUCK_AFTER = 15 * 60.0
# 2026-01-15 03:00 UTC == 22:00 EST: outside the default digest window.
_OUTSIDE_WINDOW = "2026-01-15T03:00:00+00:00"

# The default forward set before #3976, pinned literally (R2).
_PRE_3976_DEFAULT = frozenset(
    {
        "task.transition",
        "task.deleted",
        "session.needs_attention",
        "pr.registered",
        "pr.ci_failed",
        "pr.review_received",
        "pr.mergeable",
        "pr.merged",
        "session.liveness_changed",
        "operator.escalation",
        "ticket.approval_failed",
        "gate.auto_approve_failed",
        "gate.auto_approve_held",
        "pr.action_taken",
        "pr.action_failed",
        "gate.ssh_key_bypassed",
        "gate.disk_pressure_bypassed",
        "requeue.review_delivery_degraded",
        "review.verdict_comment_skipped",
        "ticket.snapshot_author_conflict",
        "outbox.entry_unverified",
        "outbox.entry_skipped",
        "outbox.entry_pending",
    }
)


def _poll(config: OrchestratorConfig | None = None, *, at: float = 0.0) -> None:
    """One poll, then join the stuck-scan worker so its pushes have landed."""
    poll_and_forward_operator_channel(config or OrchestratorConfig(), clock=lambda: at)
    assert wait_for_stuck_scan()


def _pushes(q: Any) -> list[dict[str, Any]]:
    return [json.loads(item["message"]) for item in drain(q)]


def _collect(config: OrchestratorConfig | None = None, *, at: float = 0.0) -> list:
    q = subscribe()
    try:
        _poll(config, at=at)
        return _pushes(q)
    finally:
        unsubscribe(q)


def _page(ticket: str | None = "T-1", **payload: object) -> OrchestratorEvent:
    body: dict[str, object] = {"client": ACME, "paused_status": "blocked", **payload}
    if ticket is not None:
        body["ticket_id"] = ticket
    return record_event(_NA, body)


def _pages(pushes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [p for p in pushes if p["event"] == _NA.value]


def _only(types: set[OrchestratorEventType]) -> OrchestratorConfig:
    return OrchestratorConfig(
        operator_channel_forward=OperatorChannelForward(event_types=frozenset(types))
    )


# --- drift guards -------------------------------------------------------------


def test_every_watched_type_is_in_default_forward_set() -> None:
    assert OperatorChannelForward().event_types >= WATCHED_TYPES


@pytest.mark.parametrize("event_type", sorted(WATCHED_TYPES))
def test_every_watched_type_is_forwarded_by_the_bridge(
    event_type: OrchestratorEventType,
) -> None:
    record_event(
        event_type,
        {
            "client": ACME,
            "ticket_id": "T-1",
            "new_bucket": "stale_30m",
            "paused_status": "x",
        },
    )

    pushes = _collect()

    assert [p["event"] for p in pushes] == [event_type.value]


# --- R2: nothing forwarded today is lost ---------------------------------------


def test_previously_forwarded_types_still_forwarded() -> None:
    current = {t.value for t in OperatorChannelForward().event_types}
    assert current >= _PRE_3976_DEFAULT


def test_channel_only_types_not_latched() -> None:
    # The ticket_id makes the event latchable: without the WATCHED_TYPES
    # exemption, the second one would be dropped as a repeat.
    payload: dict[str, object] = {"client": ACME, "ticket_id": "T-1", "pr": 7}
    record_event(OrchestratorEventType.PR_MERGED, payload)
    record_event(OrchestratorEventType.PR_MERGED, payload)

    pushes = _collect()

    assert [p["event"] for p in pushes] == ["pr.merged", "pr.merged"]


def test_override_stays_authoritative() -> None:
    for event_type in sorted(WATCHED_TYPES):
        record_event(event_type, {"client": ACME, "ticket_id": "T-1"})
    record_event(OrchestratorEventType.PR_MERGED, {"client": ACME})

    pushes = _collect(_only({OrchestratorEventType.PR_MERGED}))

    assert [p["event"] for p in pushes] == ["pr.merged"]


def test_liveness_floor_override_still_forwards_stale_15m() -> None:
    event = OrchestratorEvent(
        type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
        payload={"client": ACME, "ticket_id": "T-1", "new_bucket": "stale_15m"},
    )
    assert Latch().clear(event) is True
    record_event(event.type, event.payload)
    record_event(event.type, event.payload)
    config = OrchestratorConfig(
        operator_channel_forward=OperatorChannelForward(
            liveness_min_bucket=LivenessBucket.STALE_15M
        )
    )

    pushes = _collect(config)

    # A cleared (non-surfaced) bucket is never latched, so both forward and
    # the saved latch stays empty, as the watch's does.
    assert [p["new_bucket"] for p in pushes] == ["stale_15m", "stale_15m"]
    record = load_cursor_record(_OPERATOR_BRIDGE_CONSUMER)
    assert record is not None
    assert record["extra"] == {"latch": {}, "latch_version": 2}


def test_default_liveness_floor_matches_surfaced_liveness() -> None:
    floor = OperatorChannelForward().liveness_min_bucket
    at_or_above = _LIVENESS_BUCKET_ORDER[_LIVENESS_BUCKET_ORDER.index(floor) :]
    assert {bucket.value for bucket in at_or_above} == SURFACED_LIVENESS


# --- R4: the watch's latch -----------------------------------------------------


_CLEARS: list[tuple[str, dict[str, object], OrchestratorEventType, dict[str, object]]]
_CLEARS = [
    (
        "T-1",
        {},
        OrchestratorEventType.TASK_TRANSITION,
        {"ticket_id": "T-1", "old_status": "blocked_on_user", "new_status": "pending"},
    ),
    ("T-1", {}, OrchestratorEventType.TICKET_REQUEUED, {"ticket_id": "T-1"}),
    ("T-1", {}, OrchestratorEventType.TASK_DELETED, {"ticket_id": "T-1"}),
    (None, {"lane": "fast"}, OrchestratorEventType.LANE_RESUMED, {"lane": "fast"}),
    (
        None,
        {"paused_status": "dispatch_loop_stale"},
        OrchestratorEventType.DISPATCH_TICK,
        {"claimed": 0},
    ),
]


@pytest.mark.parametrize(
    ("ticket", "page_extra", "clear_type", "clear_payload"),
    _CLEARS,
    ids=[c[2].value for c in _CLEARS],
)
def test_repeat_page_suppressed_until_resolved(
    ticket: str | None,
    page_extra: dict[str, object],
    clear_type: OrchestratorEventType,
    clear_payload: dict[str, object],
) -> None:
    _page(ticket, **page_extra)
    _page(ticket, **page_extra)
    record_event(clear_type, {"client": ACME, **clear_payload})
    _page(ticket, **page_extra)

    pages = _pages(_collect())

    assert len(pages) == 2


def test_per_ticket_dispatch_tick_clears_nothing() -> None:
    _page(None, paused_status="dispatch_loop_stale")
    record_event(
        OrchestratorEventType.DISPATCH_TICK, {"client": ACME, "ticket_id": "T-9"}
    )
    _page(None, paused_status="dispatch_loop_stale")

    assert len(_pages(_collect())) == 1


def test_park_entry_transition_keeps_latch() -> None:
    _page()
    record_event(
        OrchestratorEventType.TASK_TRANSITION,
        {
            "client": ACME,
            "ticket_id": "T-1",
            "old_status": "running",
            "new_status": "blocked_on_user",
        },
    )
    _page()

    pushes = _collect()

    assert len(_pages(pushes)) == 1
    assert "task.transition" in [p["event"] for p in pushes]


def test_changed_renotify_marker_repages() -> None:
    _page(renotify_marker="a")
    _page(renotify_marker="a")
    _page(renotify_marker="b")

    assert len(_pages(_collect())) == 2


def _outage_page(**payload: object) -> OrchestratorEvent:
    """The gh-availability outage page: one per episode, no client or ticket."""
    body: dict[str, object] = {
        "client": "",
        "ticket_id": None,
        "paused_status": "gh_availability_outage",
        **payload,
    }
    return record_event(_NA, body)


def test_client_less_page_is_never_repeat_suppressed() -> None:
    """R2: the channel forwarded every outage episode before #3976, and no
    clear event resolves that key, so a latch would hide every later episode."""
    q = subscribe()
    try:
        _outage_page()
        _poll()
        first = _pages(_pushes(q))
        record_event(OrchestratorEventType.DISPATCH_TICK, {"claimed": 0})
        _outage_page()
        _poll()
        second = _pages(_pushes(q))
    finally:
        unsubscribe(q)

    assert len(first) == 1
    assert len(second) == 1


def test_client_scoped_ticket_page_with_the_outage_shape_is_still_suppressed() -> None:
    """The client name alone does not exempt a page: a ticket-keyed one is
    resolvable (a transition clears it), so it still latches."""
    q = subscribe()
    try:
        _outage_page(client=ACME, ticket_id="T-1")
        _poll()
        first = _pages(_pushes(q))
        record_event(OrchestratorEventType.DISPATCH_TICK, {"claimed": 0})
        _outage_page(client=ACME, ticket_id="T-1")
        _poll()
        second = _pages(_pushes(q))
    finally:
        unsubscribe(q)

    assert len(first) == 1
    assert second == []


@pytest.mark.parametrize(
    "status", ["host_tmp_exhausted", "freshness_gate_blocked", "gh_availability_outage"]
)
def test_client_bearing_page_without_ticket_or_lane_is_never_repeat_suppressed(
    status: str,
) -> None:
    """R2: no clear event resolves the ``*``-slot key of a page that names a
    client but neither ticket nor lane, so latching it hides every later episode."""
    q = subscribe()
    try:
        _page(None, paused_status=status)
        _poll()
        first = _pages(_pushes(q))
        record_event(OrchestratorEventType.DISPATCH_TICK, {"client": ACME})
        _page(None, paused_status=status)
        _poll()
        second = _pages(_pushes(q))
    finally:
        unsubscribe(q)

    assert len(first) == 1
    assert len(second) == 1


def test_ticketless_liveness_page_is_forwarded_each_episode() -> None:
    liveness = OrchestratorEventType.SESSION_LIVENESS_CHANGED
    for bucket in ("stale_30m", "live", "stale_30m"):
        record_event(
            liveness, {"client": ACME, "ticket_id": None, "new_bucket": bucket}
        )

    pushes = _collect()

    assert [p["new_bucket"] for p in pushes] == ["stale_30m", "stale_30m"]


def test_lane_keyed_page_is_still_suppressed() -> None:
    _page(None, lane="fast")
    _page(None, lane="fast")

    assert len(_pages(_collect())) == 1


def test_non_surfaced_liveness_bucket_clears_liveness_key() -> None:
    liveness = OrchestratorEventType.SESSION_LIVENESS_CHANGED
    for bucket in ("stale_30m", "stale_30m", "live", "stale_30m"):
        record_event(
            liveness, {"client": ACME, "ticket_id": "T-1", "new_bucket": bucket}
        )

    pushes = _collect()

    assert [p["new_bucket"] for p in pushes] == ["stale_30m", "stale_30m"]


def test_liveness_recovery_is_read_while_liveness_forwarding_is_disabled() -> None:
    """A recovery recorded while the override drops liveness must still clear
    the latch, or the next stall episode is hidden once it is re-enabled."""
    liveness = OrchestratorEventType.SESSION_LIVENESS_CHANGED
    stalled: dict[str, object] = {
        "client": ACME,
        "ticket_id": "T-1",
        "new_bucket": "stale_30m",
    }
    record_event(liveness, stalled)
    first = _collect()

    record_event(liveness, {**stalled, "new_bucket": "live"})
    record_event(OrchestratorEventType.PR_MERGED, {"client": ACME})
    while_disabled = _collect(_only({OrchestratorEventType.PR_MERGED}))

    record_event(liveness, stalled)
    second = _collect()

    assert [p["new_bucket"] for p in first] == ["stale_30m"]
    assert [p["event"] for p in while_disabled] == ["pr.merged"]
    assert [p["new_bucket"] for p in second] == ["stale_30m"]


def test_channel_and_watch_admit_the_same_events() -> None:
    script = [
        _page("T-1"),
        _page("T-1"),
        _page("T-2"),
        record_event(
            OrchestratorEventType.SESSION_TIMED_OUT,
            {"client": ACME, "ticket_id": "T-1"},
        ),
        record_event(
            OrchestratorEventType.SESSION_TIMED_OUT,
            {"client": ACME, "ticket_id": "T-1"},
        ),
        record_event(
            OrchestratorEventType.TICKET_REQUEUED, {"client": ACME, "ticket_id": "T-1"}
        ),
        _page("T-1"),
        _page("T-2", renotify_marker="r2"),
        record_event(
            OrchestratorEventType.TASK_TRANSITION,
            {
                "client": ACME,
                "ticket_id": "T-2",
                "old_status": "running",
                "new_status": "blocked_on_user",
            },
        ),
        _page("T-2", renotify_marker="r2"),
    ]
    latch = Latch()
    watch_ids = [
        e.id
        for e in script
        if not latch.clear(e) and e.type in WATCHED_TYPES and latch.admit(e)
    ]

    pushes = _collect()

    channel_ids = [
        p["id"] for p in pushes if OrchestratorEventType(p["event"]) in WATCHED_TYPES
    ]
    assert channel_ids == watch_ids


def test_clear_types_are_read_even_when_not_forwarded() -> None:
    _page(None, paused_status="dispatch_loop_stale")
    record_event(OrchestratorEventType.DISPATCH_TICK, {"client": ACME})
    _page(None, paused_status="dispatch_loop_stale")

    pushes = _collect(_only({_NA}))

    assert [p["event"] for p in pushes] == [_NA.value, _NA.value]


def test_transition_into_failed_forwards_and_clears() -> None:
    _page()
    record_event(
        OrchestratorEventType.TASK_TRANSITION,
        {
            "client": ACME,
            "ticket_id": "T-1",
            "old_status": "running",
            "new_status": "failed",
        },
    )
    _page()

    pushes = _collect()

    assert [p["event"] for p in pushes] == [_NA.value, "task.transition", _NA.value]


def test_latch_persists_in_cursor_record() -> None:
    _page()
    assert len(_collect()) == 1
    _page()
    assert _collect() == []

    record = load_cursor_record(_OPERATOR_BRIDGE_CONSUMER)
    assert record is not None
    extra = record["extra"]
    assert isinstance(extra, dict)
    cursor = record["cursor"]
    assert isinstance(cursor, str)
    save_cursor_record(_OPERATOR_BRIDGE_CONSUMER, cursor, {**extra, "latch_version": 1})
    _page()
    assert len(_collect()) == 1


def test_latch_dropped_when_cursor_event_pruned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _page()
    assert len(_collect()) == 1
    repeat = _page()
    prune_events(keep=1)

    with caplog.at_level(logging.WARNING):
        pushes = _collect()

    assert [p["id"] for p in pushes] == [repeat.id]
    assert "no longer in the inbox" in caplog.text


def test_latch_kept_when_cursor_event_still_in_inbox() -> None:
    _page()
    assert len(_collect()) == 1
    record_event(OrchestratorEventType.PR_MERGED, {"client": ACME})
    _page()

    pushes = _collect()

    assert [p["event"] for p in pushes] == ["pr.merged"]


# --- R3: next_command ----------------------------------------------------------


def test_watched_push_carries_the_rows_next_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_acme_client(tmp_path, monkeypatch)
    seed_queue([make_task(status=QueueItemStatus.PENDING)])
    _page(ACME_TICKET)

    (push,) = _collect()

    assert push["next_command"] == f"cw dev-queue wait {ACME_TICKET} -c {ACME}"


def test_unknown_ticket_next_command_is_null() -> None:
    _page("T-GHOST")

    (push,) = _collect()

    assert "next_command" in push
    assert push["next_command"] is None


def test_non_watched_type_has_no_next_command() -> None:
    record_event(OrchestratorEventType.PR_MERGED, {"client": ACME})

    (push,) = _collect()

    assert "next_command" not in push


def test_payload_next_command_wins() -> None:
    _page(next_command="from-payload")

    (push,) = _collect()

    assert push["next_command"] == "from-payload"


def test_resolver_error_forwards_with_null_and_advances_cursor(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*_args: object) -> str:
        msg = "resolver broke"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.operator_attention.next_command_for_event", boom)
    event = _page()

    with caplog.at_level(logging.ERROR):
        (push,) = _collect()

    assert push["next_command"] is None
    assert load_cursor(_OPERATOR_BRIDGE_CONSUMER) == event.id
    assert "next-command" in caplog.text


# --- STUCK ---------------------------------------------------------------------


def _stuck_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_acme_client(tmp_path, monkeypatch, lanes=(DEFAULT_LANE,))
    seed_queue([make_task(status=QueueItemStatus.PENDING, lane=DEFAULT_LANE)])
    write_stuck_lane()


def _stuck(pushes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [p for p in pushes if p["event"] == "task.pending_stuck"]


def test_stuck_row_pushed_once_after_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stuck_row(tmp_path, monkeypatch)

    assert _collect(at=0.0) == []
    assert len(_stuck(_collect(at=_STUCK_AFTER))) == 1
    assert _collect(at=_STUCK_AFTER + 60) == []


def test_stuck_payload_keys_and_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stuck_row(tmp_path, monkeypatch)
    (probe,) = scan_pending(
        [make_task(status=QueueItemStatus.PENDING, lane=DEFAULT_LANE)],
        now=datetime.now(UTC),
    )
    assert probe.block is not None
    _collect(at=0.0)
    q = subscribe()
    try:
        _poll(at=_STUCK_AFTER)
        (item,) = drain(q)
    finally:
        unsubscribe(q)
    push = json.loads(item["message"])

    assert set(push) == {
        "event",
        "ticket_id",
        "client",
        "lane",
        "code",
        "detail",
        "pending_minutes",
        "next_command",
        "created_at",
    }
    assert push["event"] == "task.pending_stuck"
    assert push["ticket_id"] == ACME_TICKET
    assert push["client"] == ACME
    assert push["lane"] == DEFAULT_LANE
    assert push["code"] == probe.block.code
    assert push["detail"] == probe.block.detail
    assert push["next_command"] == probe.block.command
    assert push["pending_minutes"] == 15
    assert item["notification_type"] == "cw-operator-event"
    assert ACME_TICKET in item["title"]


def test_no_scan_inside_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    seed_queue([make_task(status=QueueItemStatus.PENDING)])
    calls: list[float] = []

    def spy(rows: object, *, now: datetime) -> list[object]:
        calls.append(now.timestamp())
        return []

    monkeypatch.setattr("cw.operator_attention.scan_pending", spy)

    _poll(at=0.0)
    _poll(at=10.0)
    _poll(at=29.0)
    _poll(at=30.0)

    assert len(calls) == 2


def test_scan_without_pending_row_builds_no_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_queue([make_task(status=QueueItemStatus.RUNNING, session_id="s")])
    calls: list[object] = []
    monkeypatch.setattr(
        "cw.operator_attention.scan_pending",
        lambda rows, **_kw: calls.append(rows) or [],
    )

    _poll(at=0.0)

    assert calls == []


def test_scan_error_does_not_block_forwarding(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seed_queue([make_task(status=QueueItemStatus.PENDING)])

    def boom(rows: object, *, now: datetime) -> list[object]:
        msg = "scan broke"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.operator_attention.scan_pending", boom)
    event = record_event(OrchestratorEventType.PR_MERGED, {"client": ACME})

    with caplog.at_level(logging.ERROR):
        pushes = _collect(at=0.0)

    assert [p["event"] for p in pushes] == ["pr.merged"]
    assert load_cursor(_OPERATOR_BRIDGE_CONSUMER) == event.id
    assert "operator stuck-scan error" in caplog.text


def test_stuck_scan_request_error_does_not_block_forwarding(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(_now: float) -> None:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.operator_attention.request_stuck_scan", boom)
    event = record_event(OrchestratorEventType.PR_MERGED, {"client": ACME})
    q = subscribe()
    try:
        with caplog.at_level(logging.ERROR):
            poll_and_forward_operator_channel(OrchestratorConfig(), clock=lambda: 0.0)
        pushes = _pushes(q)
    finally:
        unsubscribe(q)

    assert [p["event"] for p in pushes] == ["pr.merged"]
    assert load_cursor(_OPERATOR_BRIDGE_CONSUMER) == event.id
    assert "operator stuck-scan error" in caplog.text


def test_stuck_push_not_digest_buffered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stuck_row(tmp_path, monkeypatch)
    with freezegun.freeze_time(_OUTSIDE_WINDOW):
        _collect(at=0.0)
        pushes = _collect(at=_STUCK_AFTER)

    assert len(_stuck(pushes)) == 1


# --- the scan runs off the poller thread ---------------------------------------

_GATE_WAIT = 5.0


def _poll_without_join(*, at: float) -> None:
    poll_and_forward_operator_channel(OrchestratorConfig(), clock=lambda: at)


def test_poll_returns_while_a_slow_scan_is_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_queue([make_task(status=QueueItemStatus.PENDING)])
    started = threading.Event()
    release = threading.Event()

    def slow(rows: object, *, now: datetime) -> list[object]:
        started.set()
        assert release.wait(_GATE_WAIT)
        return []

    monkeypatch.setattr("cw.operator_attention.scan_pending", slow)
    try:
        _poll_without_join(at=0.0)
        assert started.wait(_GATE_WAIT)
        assert not release.is_set()
    finally:
        release.set()
    assert wait_for_stuck_scan()


def test_scan_still_running_is_skipped_not_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_queue([make_task(status=QueueItemStatus.PENDING)])
    started = threading.Event()
    release = threading.Event()
    calls: list[float] = []

    def slow(rows: object, *, now: datetime) -> list[object]:
        calls.append(now.timestamp())
        started.set()
        assert release.wait(_GATE_WAIT)
        return []

    monkeypatch.setattr("cw.operator_attention.scan_pending", slow)
    try:
        _poll_without_join(at=0.0)
        assert started.wait(_GATE_WAIT)
        _poll_without_join(at=30.0)  # due, but the first scan still runs
    finally:
        release.set()
    assert wait_for_stuck_scan()
    assert len(calls) == 1

    _poll(at=45.0)  # the skipped due consumed its interval: not due again
    assert len(calls) == 1
    _poll(at=60.0)
    assert len(calls) == 2


def test_scan_failure_is_logged_and_the_next_due_scan_still_runs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seed_queue([make_task(status=QueueItemStatus.PENDING)])
    calls: list[float] = []

    def flaky(rows: object, *, now: datetime) -> list[object]:
        calls.append(now.timestamp())
        if len(calls) == 1:
            msg = "scan broke"
            raise RuntimeError(msg)
        return []

    monkeypatch.setattr("cw.operator_attention.scan_pending", flaky)

    with caplog.at_level(logging.ERROR):
        _poll(at=0.0)
    assert "operator stuck-scan error" in caplog.text
    _poll(at=30.0)

    assert len(calls) == 2
