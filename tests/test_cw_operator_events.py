"""Tests for cw_operator_events: operator-attention filter + inbox->SSE bridge.

RFC 0008 W3 (#1002). ``cw_operator_events`` is a sibling of
``cw_queue_events_server``/``cw_pr_events_server`` — its append/subscribe/
broadcast machinery is shared via ``EventBus`` (``cw.event_bus``,
#1303), mirroring that pair's own migration onto the same core; it still owns
its own subscriber registry and MCP route builder.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
from collections.abc import Awaitable, Callable, Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import cw.cw_operator_events as _operator_mod
from cw.cw_operator_events import (
    _NOTIFICATION_TYPE,
    _OPERATOR_BRIDGE_CONSUMER,
    _admits,
    _build_operator_notification,
    broadcast,
    poll_and_forward_operator_channel,
    shape_queued,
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
from cw.subscription_registry import SubscriptionRegistry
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
    """Reset the in-memory offset counter between tests."""
    with _operator_mod._file_lock:
        _operator_mod._event_offset[0] = 0
    yield
    with _operator_mod._file_lock:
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
        from tests._shared.channel_proxy import drive_sse_route, find_mount_app

        broadcast(_operator_event("before-connect"))
        app = find_mount_app(
            _operator_mod.build_operator_routes(SubscriptionRegistry()), "/sse/operator"
        )

        def _after() -> bytes:
            broadcast(_operator_event("after-connect"))
            return b"after-connect"

        body = drive_sse_route(
            app,
            query_string=b"client_id=acme",
            broadcast_after_subscribe=_after,
            patch_subscribe=_operator_mod,
            monkeypatch=monkeypatch,
            path="/sse/operator/",
        )

        assert b"before-connect" not in body
        assert b"after-connect" in body

    def test_ack_route_and_cursor_surface_are_gone(self) -> None:
        pytest.importorskip("starlette", reason="requires mcp extras")
        paths = [
            getattr(route, "path", None)
            for route in _operator_mod.build_operator_routes(SubscriptionRegistry())
        ]
        assert paths == ["/sse/operator", "/messages/operator"]
        assert "/operator/ack" not in paths
        for name in (
            "_cursors",
            "ack_offset",
            "handle_post_operator_ack",
            "subscribe_with_cursor",
            "_load_cursors",
            "AckRequest",
        ):
            assert not hasattr(_operator_mod, name), name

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


# ---------------------------------------------------------------------------
# Per-connection registry on the operator route (#3979)
# ---------------------------------------------------------------------------

_CONN = "c0ffee00" + "1" * 24


def _client_record(marker: str, client: str = "acme") -> dict[str, str]:
    return _operator_event(
        json.dumps({"event": "task.transition", "client": client, "marker": marker})
    )


def _scope(query: bytes) -> dict[str, object]:
    return {
        "type": "http",
        "method": "GET",
        "path": "/sse/operator/",
        "root_path": "",
        "query_string": query,
        "headers": [],
    }


def _drive_registered_route(
    registry: SubscriptionRegistry,
    query: bytes,
    script: Callable[[list[bytes]], Awaitable[None]],
) -> bytes:
    """Run the real operator route until *script* (given the body so far) ends."""
    import anyio

    from tests._shared.channel_proxy import find_mount_app, run_sse_route

    app = find_mount_app(_operator_mod.build_operator_routes(registry), "/sse/operator")
    body: list[bytes] = []

    async def _send(message: dict[str, Any]) -> None:
        chunk = message.get("body")
        if isinstance(chunk, bytes):
            body.append(chunk)

    async def _client() -> None:
        await script(body)

    # The route ends by disconnect, also when *script* raises (#4350).
    anyio.run(run_sse_route, app, _scope(query), _send, _client)
    return b"".join(body)


async def _until(predicate: Callable[[], bool]) -> None:
    import anyio

    # Polls a condition set by another task. Two seconds, well inside the
    # client's budget in run_sse_route, so a stuck condition raises this
    # AssertionError rather than a budget timeout (#4350).
    for _ in range(200):
        if predicate():
            return
        await anyio.sleep(0.01)
    raise AssertionError(predicate)


async def _assert_held_while_unregistered() -> None:
    """Give the drain time to run, then require the record to still be queued."""
    import anyio

    await anyio.sleep(0.3)
    assert not _operator_mod._subscribers[0].empty()


class TestOperatorRouteDisconnect:
    """R2 depends on it: a client that goes is dropped even if sent nothing."""

    def test_failing_client_script_closes_its_streams(
        self, tmp_events_dir: Path
    ) -> None:
        """A failing client script ends the route with no warning at all (#4350).

        An unclosed stream is one of those warnings.
        """
        import gc
        import warnings

        pytest.importorskip("starlette", reason="requires mcp extras")

        async def _script(_body: list[bytes]) -> None:
            await _until(lambda: False)

        registry = SubscriptionRegistry()
        # Finalize earlier tests' garbage outside the window below.
        gc.collect()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with pytest.raises(AssertionError):
                _drive_registered_route(registry, b"connection_id=", _script)
            gc.collect()
        assert [str(w.message) for w in caught] == []
        assert _operator_mod._subscribers == []

    def test_disconnect_with_connection_id_empties_the_registry(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("starlette", reason="requires mcp extras")
        from tests._shared.channel_proxy import drive_sse_route, find_mount_app

        registry = SubscriptionRegistry()
        seen: list[int] = []
        real_connect = registry.connect

        def _connect(connection_id: str) -> int:
            seen.append(real_connect(connection_id))
            return seen[-1]

        monkeypatch.setattr(registry, "connect", _connect)
        app = find_mount_app(
            _operator_mod.build_operator_routes(registry), "/sse/operator"
        )

        drive_sse_route(
            app,
            query_string=f"connection_id={_CONN}".encode(),
            broadcast_after_subscribe=lambda: b"",
            patch_subscribe=_operator_mod,
            monkeypatch=monkeypatch,
            path="/sse/operator/",
            disconnect=True,
        )

        assert seen, "the route never registered the connection"
        assert registry.snapshot() == []
        assert _operator_mod._subscribers == []

    def test_disconnect_without_connection_id_unsubscribes(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("starlette", reason="requires mcp extras")
        from tests._shared.channel_proxy import drive_sse_route, find_mount_app

        registry = SubscriptionRegistry()
        app = find_mount_app(
            _operator_mod.build_operator_routes(registry), "/sse/operator"
        )

        drive_sse_route(
            app,
            query_string=b"",
            broadcast_after_subscribe=lambda: b"",
            patch_subscribe=_operator_mod,
            monkeypatch=monkeypatch,
            path="/sse/operator/",
            disconnect=True,
        )

        assert _operator_mod._subscribers == []
        assert registry.snapshot() == []


class TestOperatorRouteRegistry:
    def test_blank_connection_id_registers_and_delivers_nothing(
        self, tmp_events_dir: Path
    ) -> None:
        pytest.importorskip("starlette", reason="requires mcp extras")
        registry = SubscriptionRegistry()

        async def _script(_body: list[bytes]) -> None:
            import anyio

            await _until(lambda: registry.get("") is not None)
            registry.mark_registered("")
            broadcast(_client_record("blank-id-record"))
            await anyio.sleep(0.3)
            assert registry.get("") is not None

        body = _drive_registered_route(registry, b"connection_id=", _script)

        assert b"blank-id-record" not in body

    def test_record_before_put_is_delivered_after_an_accepted_put(
        self, tmp_events_dir: Path
    ) -> None:
        pytest.importorskip("starlette", reason="requires mcp extras")
        registry = SubscriptionRegistry()

        async def _script(body: list[bytes]) -> None:
            await _until(lambda: registry.get(_CONN) is not None)
            broadcast(_client_record("held-record"))
            await _assert_held_while_unregistered()
            registry.replace_scope(_CONN, client="acme", lanes=(), tickets=())
            await _until(lambda: b"held-record" in b"".join(body))

        _drive_registered_route(registry, f"connection_id={_CONN}".encode(), _script)

    def test_record_before_put_is_discarded_after_a_rejected_put(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("starlette", reason="requires mcp extras")
        registry = SubscriptionRegistry()
        # The drain pulls a record off the queue before shaping it on a worker
        # thread, so an empty queue does not mean "judged". Record the shaping
        # return for the held record and wait on that barrier instead (#3979
        # flake under xdist load).
        judged: list[object] = []
        real_shape = _operator_mod.shape_queued

        def _recording_shape(
            notification: dict[str, Any],
            connection_id: str,
            token: int,
            reg: SubscriptionRegistry,
        ) -> dict[str, Any] | None:
            result = real_shape(notification, connection_id, token, reg)
            if "held-record" in json.dumps(notification):
                judged.append(result)
            return result

        monkeypatch.setattr(_operator_mod, "shape_queued", _recording_shape)

        async def _script(body: list[bytes]) -> None:
            await _until(lambda: registry.get(_CONN) is not None)
            broadcast(_client_record("held-record"))
            await _assert_held_while_unregistered()
            registry.mark_registered(_CONN)  # a rejected PUT: scope stays empty
            await _until(lambda: len(judged) == 1)
            assert judged == [None]
            # The held record is judged and discarded before the scope changes,
            # so the later record proves it was not sent under the new scope.
            registry.replace_scope(_CONN, client="acme", lanes=(), tickets=())
            broadcast(_client_record("later-record"))
            await _until(lambda: b"later-record" in b"".join(body))

        body = _drive_registered_route(
            registry, f"connection_id={_CONN}".encode(), _script
        )

        assert b"held-record" not in body

    def test_other_clients_record_is_not_delivered(self, tmp_events_dir: Path) -> None:
        pytest.importorskip("starlette", reason="requires mcp extras")
        registry = SubscriptionRegistry()

        async def _script(body: list[bytes]) -> None:
            await _until(lambda: registry.get(_CONN) is not None)
            registry.replace_scope(_CONN, client="acme", lanes=(), tickets=())
            broadcast(_client_record("other-record", client="globex"))
            broadcast(_client_record("own-record"))
            await _until(lambda: b"own-record" in b"".join(body))

        body = _drive_registered_route(
            registry, f"connection_id={_CONN}".encode(), _script
        )

        assert b"other-record" not in body


class TestShapeQueued:
    def test_shaping_failure_skips_the_record_and_keeps_the_entry(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import cw.subscription_matching as matching

        registry = SubscriptionRegistry()
        token = registry.connect(_CONN)
        registry.replace_scope(_CONN, client="acme", lanes=(), tickets=())
        real = matching.shape_record
        calls: list[int] = []

        def _flaky(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) == 1:
                msg = "boom"
                raise RuntimeError(msg)
            return real(*args, **kwargs)

        monkeypatch.setattr(matching, "shape_record", _flaky)
        record = _client_record("x")

        with caplog.at_level(logging.WARNING, logger="cw.cw_operator_events"):
            first = shape_queued(record, _CONN, token, registry)
            second = shape_queued(record, _CONN, token, registry)

        assert first is None
        assert second == record
        assert registry.get(_CONN) is not None
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert _CONN[:8] in errors[0].getMessage()
        assert all(_CONN not in r.getMessage() for r in caplog.records)

    def test_unreadable_queue_still_filters_by_client(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _unreadable() -> None:
            msg = "queue unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.storage.load_dev_queue", _unreadable)
        registry = SubscriptionRegistry()
        token = registry.connect(_CONN)
        registry.replace_scope(_CONN, client="acme", lanes=("fast",), tickets=())
        own = _client_record("own-record")
        other = _client_record("other-record", client="globex")

        with caplog.at_level(logging.WARNING, logger="cw.cw_operator_events"):
            sent = shape_queued(own, _CONN, token, registry)
            dropped = shape_queued(other, _CONN, token, registry)

        assert sent == own
        assert dropped is None
        assert caplog.records
        assert {r.levelno for r in caplog.records} == {logging.WARNING}
        assert all(_CONN[:8] in r.getMessage() for r in caplog.records)
        assert all(_CONN not in r.getMessage() for r in caplog.records)

    def test_stale_token_or_unknown_connection_sends_nothing(self) -> None:
        registry = SubscriptionRegistry()
        old = registry.connect(_CONN)
        registry.connect(_CONN)
        registry.replace_scope(_CONN, client="acme", lanes=(), tickets=())
        assert shape_queued(_client_record("x"), _CONN, old, registry) is None
        assert shape_queued(_client_record("x"), "missing", 1, registry) is None
