"""Tests for cw_operator_events: operator-attention filter + inbox->SSE bridge.

RFC 0008 W3 (#1002). ``cw_operator_events`` is a sibling of
``cw_queue_events_server``/``cw_pr_events_server`` — its append/subscribe/
broadcast/cursor machinery is shared via ``EventBus`` (``cw.event_bus``,
#1303), mirroring that pair's own migration onto the same core; it still owns
its own subscriber registry and MCP route builder.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import cw.cw_operator_events as _operator_mod
from cw.cw_operator_events import (
    _NOTIFICATION_TYPE,
    _OPERATOR_BRIDGE_CONSUMER,
    _admits,
    _build_operator_notification,
    ack_offset,
    broadcast,
    poll_and_forward_operator_channel,
    subscribe,
    unsubscribe,
)
from cw.events import advance_cursor, load_cursor, record_event
from cw.models import (
    CwState,
    LivenessBucket,
    OperatorChannelForward,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
    QueueItemStatus,
)
from cw.reconcile.liveness import record_session_liveness_changes
from tests._reconcile_helpers import (
    _api_error_then_cost_state_records,
    _mk_headless_daemon_session,
    _write_transcript_records,
)
from tests._shared.dispatch_fixtures import assert_cursor_miss_count


@pytest.fixture(autouse=True)
def _reset_operator_subscribers() -> Generator[None]:
    """Clear the operator-channel subscriber list between tests."""
    with _operator_mod._lock:
        _operator_mod._subscribers.clear()
    yield
    with _operator_mod._lock:
        _operator_mod._subscribers.clear()


@pytest.fixture(autouse=True)
def _reset_operator_channel_state() -> Generator[None]:
    """Reset durable-replay in-memory state between tests."""
    with _operator_mod._file_lock:
        _operator_mod._cursors.clear()
        _operator_mod._event_offset[0] = 0
    yield
    with _operator_mod._file_lock:
        _operator_mod._cursors.clear()
        _operator_mod._event_offset[0] = 0


# ---------------------------------------------------------------------------
# TestAdmitsFilterEngine
# ---------------------------------------------------------------------------


class TestAdmitsFilterEngine:
    def _default_forward(self) -> OperatorChannelForward:
        return OperatorChannelForward()

    def test_event_type_not_in_forward_set_dropped(self) -> None:
        forward = OperatorChannelForward(
            event_types=frozenset({OrchestratorEventType.TASK_DELETED})
        )
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_NEEDS_ATTENTION, payload={}
        )
        assert _admits(event, forward) is False

    @pytest.mark.parametrize(
        "status",
        [
            QueueItemStatus.BLOCKED_ON_USER,
            QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            QueueItemStatus.COMPLETED,
            QueueItemStatus.FAILED,
            QueueItemStatus.CANCELLED,
        ],
    )
    def test_task_transition_admitted_for_default_statuses(
        self, status: QueueItemStatus
    ) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.TASK_TRANSITION,
            payload={"old_status": "running", "new_status": str(status)},
        )
        assert _admits(event, self._default_forward()) is True

    def test_task_transition_dropped_for_pending(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.TASK_TRANSITION,
            payload={"old_status": "pending", "new_status": "pending"},
        )
        assert _admits(event, self._default_forward()) is False

    def test_task_transition_dropped_for_running(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.TASK_TRANSITION,
            payload={"old_status": "pending", "new_status": "running"},
        )
        assert _admits(event, self._default_forward()) is False

    def test_task_transition_override_widens_admitted_set(self) -> None:
        forward = OperatorChannelForward(
            task_transition_statuses=frozenset({QueueItemStatus.RUNNING})
        )
        event = OrchestratorEvent(
            type=OrchestratorEventType.TASK_TRANSITION,
            payload={"old_status": "pending", "new_status": "running"},
        )
        assert _admits(event, forward) is True

    def test_task_deleted_always_admitted(self) -> None:
        event = OrchestratorEvent(type=OrchestratorEventType.TASK_DELETED, payload={})
        assert _admits(event, self._default_forward()) is True

    def test_session_needs_attention_always_admitted(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_NEEDS_ATTENTION, payload={}
        )
        assert _admits(event, self._default_forward()) is True

    @pytest.mark.parametrize(
        "event_type",
        [
            OrchestratorEventType.PR_REGISTERED,
            OrchestratorEventType.PR_CI_FAILED,
            OrchestratorEventType.PR_REVIEW_RECEIVED,
            OrchestratorEventType.PR_MERGEABLE,
            OrchestratorEventType.PR_MERGED,
        ],
    )
    def test_pr_star_always_admitted(self, event_type: OrchestratorEventType) -> None:
        event = OrchestratorEvent(type=event_type, payload={})
        assert _admits(event, self._default_forward()) is True

    def test_operator_escalation_admitted_by_default(self) -> None:
        """OPERATOR_ESCALATION forwards unconditionally (#1015, Q3)."""
        event = OrchestratorEvent(
            type=OrchestratorEventType.OPERATOR_ESCALATION, payload={}
        )
        assert _admits(event, self._default_forward()) is True

    def test_requeue_review_delivery_degraded_admitted_by_default(self) -> None:
        """REQUEUE_REVIEW_DELIVERY_DEGRADED forwards unconditionally (#1730)."""
        event = OrchestratorEvent(
            type=OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED, payload={}
        )
        assert _admits(event, self._default_forward()) is True

    @pytest.mark.parametrize(
        "event_type",
        [
            OrchestratorEventType.REVIEW_VERDICT_COMMENT_SKIPPED,
            OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT,
        ],
    )
    def test_review_attention_signals_admitted_by_default(
        self, event_type: OrchestratorEventType
    ) -> None:
        """The #3055 comment-skipped and #3712 author-conflict signals forward."""
        event = OrchestratorEvent(type=event_type, payload={})
        assert _admits(event, self._default_forward()) is True

    @pytest.mark.parametrize(
        "event_type",
        [
            OrchestratorEventType.REVIEW_OPERATOR_CONTEXT_UNDELIVERED,
            OrchestratorEventType.TICKET_SNAPSHOT_DEGRADED,
        ],
    )
    def test_retired_and_per_pass_events_not_forwarded_by_default(
        self, event_type: OrchestratorEventType
    ) -> None:
        """RFC 0019 T2 (#3712): the retired signal and the per-pass noise stay out."""
        event = OrchestratorEvent(type=event_type, payload={})
        assert _admits(event, self._default_forward()) is False

    def test_retired_verdict_comment_unverified_not_forwarded_by_default(self) -> None:
        """RFC 0019 O3 (#3707): the member stays historical, out of the default set.

        It is still accepted when an operator names it in an explicit list.
        """
        event = OrchestratorEvent(
            type=OrchestratorEventType.REVIEW_VERDICT_COMMENT_UNVERIFIED, payload={}
        )
        assert _admits(event, self._default_forward()) is False

    @pytest.mark.parametrize(
        "event_type",
        [
            OrchestratorEventType.OUTBOX_ENTRY_UNVERIFIED,
            OrchestratorEventType.OUTBOX_ENTRY_SKIPPED,
            OrchestratorEventType.OUTBOX_ENTRY_PENDING,
        ],
    )
    def test_outbox_attention_signals_admitted_by_default(
        self, event_type: OrchestratorEventType
    ) -> None:
        """The #3706 outbox drain's attention events forward unconditionally."""
        event = OrchestratorEvent(type=event_type, payload={})
        assert _admits(event, self._default_forward()) is True

    def test_outbox_entry_delivered_not_admitted_by_default(self) -> None:
        """``outbox.entry_delivered`` is an audit record only (#3706)."""
        event = OrchestratorEvent(
            type=OrchestratorEventType.OUTBOX_ENTRY_DELIVERED, payload={}
        )
        assert _admits(event, self._default_forward()) is False

    def test_concierge_recovered_not_admitted_by_default(self) -> None:
        """CONCIERGE_RECOVERED is audit-trail only — NOT in the default
        forward set (#1015, Q3)."""
        event = OrchestratorEvent(
            type=OrchestratorEventType.CONCIERGE_RECOVERED, payload={}
        )
        assert _admits(event, self._default_forward()) is False

    def test_liveness_changed_admitted_at_stale_30m(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
            payload={"new_bucket": "stale_30m"},
        )
        assert _admits(event, self._default_forward()) is True

    def test_liveness_changed_admitted_at_stale_45m(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
            payload={"new_bucket": "stale_45m"},
        )
        assert _admits(event, self._default_forward()) is True

    def test_liveness_changed_dropped_below_stale_30m(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
            payload={"new_bucket": "stale_15m"},
        )
        assert _admits(event, self._default_forward()) is False

    def test_liveness_changed_dropped_at_live(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
            payload={"new_bucket": "live"},
        )
        assert _admits(event, self._default_forward()) is False

    def test_liveness_changed_override_lowers_threshold(self) -> None:
        forward = OperatorChannelForward(liveness_min_bucket=LivenessBucket.STALE_15M)
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
            payload={"new_bucket": "stale_15m"},
        )
        assert _admits(event, forward) is True

    def test_liveness_changed_malformed_bucket_dropped(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
            payload={"new_bucket": "not-a-real-bucket"},
        )
        assert _admits(event, self._default_forward()) is False

    def test_liveness_changed_missing_bucket_dropped(self) -> None:
        """payload.get("new_bucket") returning None (non-str) is dropped."""
        event = OrchestratorEvent(
            type=OrchestratorEventType.SESSION_LIVENESS_CHANGED,
            payload={},
        )
        assert _admits(event, self._default_forward()) is False


# ---------------------------------------------------------------------------
# TestBuildOperatorNotification
# ---------------------------------------------------------------------------


class TestBuildOperatorNotification:
    def test_notification_type_field(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.TASK_DELETED,
            payload={"ticket_id": "T-1"},
            correlation_id="T-1",
        )
        notif = _build_operator_notification(event)
        assert notif["notification_type"] == _NOTIFICATION_TYPE

    def test_message_field_is_valid_json_with_event_and_payload(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.TASK_DELETED,
            payload={"ticket_id": "T-1", "client": "acme"},
            correlation_id="T-1",
        )
        notif = _build_operator_notification(event)
        data = json.loads(notif["message"])
        assert data["event"] == "task.deleted"
        assert data["ticket_id"] == "T-1"
        assert data["client"] == "acme"
        assert data["correlation_id"] == "T-1"
        assert data["id"] == event.id

    def test_title_present(self) -> None:
        event = OrchestratorEvent(type=OrchestratorEventType.TASK_DELETED, payload={})
        notif = _build_operator_notification(event)
        assert isinstance(notif["title"], str)
        assert notif["title"]

    def test_title_includes_correlation_id(self) -> None:
        event = OrchestratorEvent(
            type=OrchestratorEventType.TASK_DELETED,
            payload={},
            correlation_id="T-99",
        )
        notif = _build_operator_notification(event)
        assert "T-99" in notif["title"]


# ---------------------------------------------------------------------------
# TestSubscriberRegistry (operator channel)
# ---------------------------------------------------------------------------


class TestSubscriberRegistry:
    def test_subscribe_adds_to_registry(self) -> None:
        q = subscribe()
        try:
            assert isinstance(q, queue.SimpleQueue)
        finally:
            unsubscribe(q)

    def test_unsubscribe_removes_from_registry(self, tmp_events_dir: Path) -> None:
        q = subscribe()
        unsubscribe(q)
        broadcast(
            {"notification_type": _NOTIFICATION_TYPE, "message": "m", "title": "t"}
        )
        assert q.empty()

    def test_broadcast_sends_to_all_queues(self, tmp_events_dir: Path) -> None:
        q1 = subscribe()
        q2 = subscribe()
        try:
            broadcast({"notification_type": _NOTIFICATION_TYPE, "x": 1})
            assert q1.get_nowait()["x"] == 1
            assert q2.get_nowait()["x"] == 1
        finally:
            unsubscribe(q1)
            unsubscribe(q2)


# ---------------------------------------------------------------------------
# TestAckOffsetOperatorChannel
# ---------------------------------------------------------------------------


class TestAckOffsetOperatorChannel:
    def test_persists_to_operator_channel_cursors_json(
        self, tmp_events_dir: Path
    ) -> None:
        from cw.config import state_dir

        for i in range(4):
            broadcast({"n": i})
        ack_offset("sub-a", 3)
        path = state_dir() / "operator-channel-cursors.json"
        assert path.exists()
        data = json.loads(path.read_text())
        assert data == {"sub-a": 3}

    def test_updates_in_memory_cursors(self, tmp_events_dir: Path) -> None:
        for i in range(4):
            broadcast({"n": i})
        ack_offset("sub-c", 4)
        assert _operator_mod._cursors["sub-c"] == 4

    def test_future_ack_raises_and_changes_nothing(self, tmp_events_dir: Path) -> None:
        for i in range(2):
            broadcast({"n": i})
        with pytest.raises(ValueError, match="frontier 2"):
            ack_offset("sub-d", 3)
        assert "sub-d" not in _operator_mod._cursors

    def test_regression_is_noop_returning_higher_cursor(
        self, tmp_events_dir: Path
    ) -> None:
        for i in range(6):
            broadcast({"n": i})
        assert ack_offset("sub-e", 5) == 5
        assert ack_offset("sub-e", 1) == 5
        assert _operator_mod._cursors["sub-e"] == 5


# ---------------------------------------------------------------------------
# TestOperatorRouteIsLiveOnly
# ---------------------------------------------------------------------------


def _operator_event(message: str) -> dict[str, str]:
    return {
        "notification_type": _NOTIFICATION_TYPE,
        "message": message,
        "title": "t",
    }


class TestOperatorRouteIsLiveOnly:
    def test_new_connection_gets_no_history_only_later_events(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Drives the real SSE route, with a client_id and no cursor (#3972)."""
        pytest.importorskip("starlette", reason="requires mcp extras")
        import anyio

        broadcast(_operator_event("before-connect"))
        app = _operator_mod.build_operator_routes()[0].app  # type: ignore[attr-defined]
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/sse/operator/",
            "root_path": "",
            "query_string": b"client_id=acme",
            "headers": [],
        }
        body: list[bytes] = []
        subscribed = anyio.Event()
        delivered = anyio.Event()

        real_subscribe = _operator_mod._bus.subscribe

        def _subscribe() -> queue.SimpleQueue[dict[str, object]]:
            q = real_subscribe()
            subscribed.set()
            return q

        # Both spellings, so a route that went back to replaying (which calls
        # the bus's own subscribe) still reaches the history assertion below.
        monkeypatch.setattr(_operator_mod, "subscribe", _subscribe)
        monkeypatch.setattr(_operator_mod._bus, "subscribe", _subscribe)

        async def _receive() -> dict[str, object]:
            await anyio.sleep_forever()
            raise AssertionError  # unreachable

        async def _send(message: dict[str, object]) -> None:
            chunk = message.get("body")
            if isinstance(chunk, bytes):
                body.append(chunk)
                if b"after-connect" in chunk:
                    delivered.set()

        async def _run() -> None:
            with anyio.fail_after(10):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(app, scope, _receive, _send)
                    await subscribed.wait()
                    broadcast(_operator_event("after-connect"))
                    await delivered.wait()
                    tg.cancel_scope.cancel()

        anyio.run(_run)

        assert b"before-connect" not in b"".join(body)

    def test_live_items_equal_persisted_records_with_contiguous_offsets(
        self, tmp_events_dir: Path
    ) -> None:
        # Live fan-out carries the persisted records, offsets included (#3214).
        live_q = subscribe()
        try:
            for i in range(3):
                broadcast(_operator_event(f"m{i}"))
            live: list[dict[str, object]] = []
            while not live_q.empty():
                live.append(live_q.get_nowait())
        finally:
            unsubscribe(live_q)

        assert [r["offset"] for r in live] == [0, 1, 2]
        assert _operator_mod._read_events_from_offset(0) == live


# ---------------------------------------------------------------------------
# TestPollAndForwardOperatorChannel
# ---------------------------------------------------------------------------


class TestPollAndForwardOperatorChannel:
    def test_empty_inbox_is_noop(self, tmp_events_dir: Path) -> None:
        config = OrchestratorConfig()
        poll_and_forward_operator_channel(config)
        assert load_cursor(_OPERATOR_BRIDGE_CONSUMER) is None

    def test_admitted_event_is_broadcast(self, tmp_events_dir: Path) -> None:
        record_event(
            OrchestratorEventType.TASK_DELETED,
            payload={"ticket_id": "T-1", "client": "acme"},
            correlation_id="T-1",
        )
        q = subscribe()
        try:
            config = OrchestratorConfig()
            poll_and_forward_operator_channel(config)
            item = q.get_nowait()
            data = json.loads(item["message"])
            assert data["event"] == "task.deleted"
            assert data["ticket_id"] == "T-1"
        finally:
            unsubscribe(q)

    def test_dropped_event_is_not_broadcast(self, tmp_events_dir: Path) -> None:
        record_event(
            OrchestratorEventType.TASK_TRANSITION,
            payload={
                "ticket_id": "T-2",
                "old_status": "pending",
                "new_status": "running",
            },
            correlation_id="T-2",
        )
        q = subscribe()
        try:
            config = OrchestratorConfig()
            poll_and_forward_operator_channel(config)
            assert q.empty()
        finally:
            unsubscribe(q)

    def test_cursor_advances_past_dropped_events(self, tmp_events_dir: Path) -> None:
        """Cursor must advance past ALL read events, not just admitted ones."""
        record_event(
            OrchestratorEventType.TASK_TRANSITION,
            payload={
                "ticket_id": "T-3",
                "old_status": "pending",
                "new_status": "running",
            },
        )
        config = OrchestratorConfig()
        poll_and_forward_operator_channel(config)
        assert load_cursor(_OPERATOR_BRIDGE_CONSUMER) is not None

        # A second call with no new events must not re-emit the dropped one.
        q = subscribe()
        try:
            poll_and_forward_operator_channel(config)
            assert q.empty()
        finally:
            unsubscribe(q)

    def test_config_override_changes_admitted_set(self, tmp_events_dir: Path) -> None:
        record_event(
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            payload={"session_id": "s1"},
        )
        config = OrchestratorConfig(
            operator_channel_forward=OperatorChannelForward(
                event_types=frozenset({OrchestratorEventType.TASK_DELETED})
            )
        )
        q = subscribe()
        try:
            poll_and_forward_operator_channel(config)
            assert q.empty()
        finally:
            unsubscribe(q)

    def test_multiple_events_all_advance_cursor(self, tmp_events_dir: Path) -> None:
        record_event(OrchestratorEventType.TASK_DELETED, payload={"ticket_id": "T-4"})
        last = record_event(
            OrchestratorEventType.TASK_DELETED, payload={"ticket_id": "T-5"}
        )
        config = OrchestratorConfig()
        poll_and_forward_operator_channel(config)
        assert load_cursor(_OPERATOR_BRIDGE_CONSUMER) == last.id

    def test_lost_cursor_replays_once_then_stays_quiet(
        self, tmp_events_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#4039: a lost bridge cursor with no forwardable event is re-pointed once."""
        config = OrchestratorConfig()
        non_forwarded = OrchestratorEventType.TICKET_ENQUEUED
        assert non_forwarded not in config.operator_channel_forward.event_types
        record_event(non_forwarded, {"n": 1})
        last = record_event(non_forwarded, {"n": 2})
        dead = "deadbeef-0000-1111-2222-333333333333"
        advance_cursor(_OPERATOR_BRIDGE_CONSUMER, dead)

        q = subscribe()
        try:
            with caplog.at_level(logging.WARNING, logger="cw.events"):
                poll_and_forward_operator_channel(config)
                poll_and_forward_operator_channel(config)
            assert q.empty()
        finally:
            unsubscribe(q)

        cursor = load_cursor(_OPERATOR_BRIDGE_CONSUMER)
        assert cursor != dead
        assert cursor == last.id
        assert_cursor_miss_count(caplog, 1)

    def test_dead_session_page_forwards_once_with_commands(
        self, tmp_events_dir: Path, tmp_path: Path
    ) -> None:
        """One death -> one forwarded page carrying the remedy fields (#2153).

        No queue row exists for the ticket, so ``_classify_event`` cannot
        digest-batch it (a HOLD_DISPOSITIONS row would). The deduped second
        sweep emits nothing, so a second poll forwards nothing.
        """
        now = datetime(2026, 1, 2, tzinfo=UTC)
        worktree = tmp_path / "wt"
        sess = _mk_headless_daemon_session(
            "T-1", worktree, datetime(2026, 1, 1, tzinfo=UTC)
        )
        _write_transcript_records(
            Path.home(),
            worktree,
            _api_error_then_cost_state_records(
                now - timedelta(minutes=50), now - timedelta(minutes=49)
            ),
        )
        state = CwState(sessions=[sess])
        config = OrchestratorConfig()

        def sweep(at: datetime) -> None:
            record_session_liveness_changes(
                state,
                now=at,
                native_live={"fake-short-id"},
                config=config,
                task_by_ticket={},
            )

        q = subscribe()
        try:
            sweep(now)
            poll_and_forward_operator_channel(config)
            forwarded = [
                json.loads(q.get_nowait()["message"]) for _ in range(q.qsize())
            ]
            pages = [d for d in forwarded if d["event"] == "session.needs_attention"]
            assert len(pages) == 1
            assert pages[0]["close_command"] == "cw spawn close --confirmed-dead T-1"
            assert pages[0]["requeue_command"] == (
                "cw dev-queue requeue T-1 -c client-a --from-cancelled"
            )
            assert pages[0]["evidence_key"] == sess.liveness_attention_evidence_key
            assert pages[0]["last_record_type"] == "cost-state"
            assert pages[0]["last_record_is_error"] is True
            assert pages[0]["last_record_ts"] is not None

            sweep(now + timedelta(minutes=61))
            poll_and_forward_operator_channel(config)
            assert q.empty()
        finally:
            unsubscribe(q)


# ---------------------------------------------------------------------------
# TestAppendEventOperatorChannel
# ---------------------------------------------------------------------------


class TestAppendEventOperatorChannel:
    def test_appends_to_operator_channel_events_jsonl(
        self, tmp_events_dir: Path
    ) -> None:
        from cw.config import state_dir
        from cw.cw_operator_events import _append_event

        _append_event({"notification_type": _NOTIFICATION_TYPE, "message": "m"})
        path = state_dir() / "operator-channel-events.jsonl"
        assert path.exists()
        lines = path.read_text().splitlines()
        assert len(lines) == 1

    def test_thread_safe_under_concurrent_appends(self, tmp_events_dir: Path) -> None:
        from cw.config import state_dir
        from cw.cw_operator_events import _append_event

        def worker() -> None:
            _append_event({"notification_type": _NOTIFICATION_TYPE, "message": "x"})

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        path = state_dir() / "operator-channel-events.jsonl"
        lines = path.read_text().splitlines()
        assert len(lines) == 10
        records = [json.loads(line) for line in lines]
        offsets = {r["offset"] for r in records}
        assert len(offsets) == 10


# ---------------------------------------------------------------------------
# TestReadEventsFromOffsetOperatorChannel
# ---------------------------------------------------------------------------


class TestReadEventsFromOffsetOperatorChannel:
    def test_returns_empty_for_missing_file(self, tmp_events_dir: Path) -> None:
        from cw.cw_operator_events import _read_events_from_offset

        assert _read_events_from_offset(0) == []

    def test_skips_blank_and_malformed_lines(self, tmp_events_dir: Path) -> None:
        from cw.config import state_dir
        from cw.cw_operator_events import (
            _OPERATOR_EVENTS_FILE,
            _read_events_from_offset,
        )

        path = state_dir() / _OPERATOR_EVENTS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"notification_type": _NOTIFICATION_TYPE, "offset": 0})
            + "\n"
            + "\n"
            + "{ partial torn line\n"
        )
        result = _read_events_from_offset(0)
        assert len(result) == 1

    def test_respects_offset_filter(self, tmp_events_dir: Path) -> None:
        from cw.cw_operator_events import _append_event, _read_events_from_offset

        _append_event({"notification_type": _NOTIFICATION_TYPE, "message": "a"})
        _append_event({"notification_type": _NOTIFICATION_TYPE, "message": "b"})
        _append_event({"notification_type": _NOTIFICATION_TYPE, "message": "c"})
        result = _read_events_from_offset(1)
        assert len(result) == 2
        assert result[0]["offset"] == 1
        assert result[1]["offset"] == 2


# ---------------------------------------------------------------------------
# TestLoadCursorsOperatorChannel
# ---------------------------------------------------------------------------


class TestLoadCursorsOperatorChannel:
    def test_returns_empty_for_missing_file(self, tmp_events_dir: Path) -> None:
        from cw.cw_operator_events import _load_cursors

        assert _load_cursors() == {}

    def test_returns_empty_on_corrupt_json(self, tmp_events_dir: Path) -> None:
        from cw.config import state_dir
        from cw.cw_operator_events import _OPERATOR_CURSORS_FILE, _load_cursors

        path = state_dir() / _OPERATOR_CURSORS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not-json")
        assert _load_cursors() == {}

    def test_returns_empty_on_unexpected_shape(self, tmp_events_dir: Path) -> None:
        from cw.config import state_dir
        from cw.cw_operator_events import _OPERATOR_CURSORS_FILE, _load_cursors

        path = state_dir() / _OPERATOR_CURSORS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([1, 2, 3]))
        assert _load_cursors() == {}


# ---------------------------------------------------------------------------
# TestLoadOffsetFromFileOperatorChannel
# ---------------------------------------------------------------------------


class TestLoadOffsetFromFileOperatorChannel:
    def test_returns_zero_when_file_missing(self, tmp_events_dir: Path) -> None:
        from cw.cw_operator_events import _load_offset_from_file

        assert _load_offset_from_file() == 0

    def test_returns_max_offset_plus_one_skipping_blank_and_malformed(
        self, tmp_events_dir: Path
    ) -> None:
        from cw.config import state_dir
        from cw.cw_operator_events import _OPERATOR_EVENTS_FILE, _load_offset_from_file

        path = state_dir() / _OPERATOR_EVENTS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({"offset": 2, "message": "a"}),
            "",
            json.dumps({"offset": 5, "message": "b"}),
            "not-json",
            json.dumps({"offset": 3, "message": "c"}),
        ]
        path.write_text("\n".join(lines) + "\n")
        assert _load_offset_from_file() == 6

    def test_ignores_non_int_offset(self, tmp_events_dir: Path) -> None:
        from cw.config import state_dir
        from cw.cw_operator_events import _OPERATOR_EVENTS_FILE, _load_offset_from_file

        path = state_dir() / _OPERATOR_EVENTS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({"offset": "bad", "message": "a"}),
            json.dumps({"offset": 4, "message": "b"}),
        ]
        path.write_text("\n".join(lines) + "\n")
        assert _load_offset_from_file() == 5
