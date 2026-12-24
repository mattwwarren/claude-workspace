"""Unit tests for ``cw.operator_attention``, the operator channel's watch glue (#3976).

The bridge-level behaviour is in ``tests/test_cw_operator_events_attention.py``.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from cw.attention_stream import LATCH_VERSION, LATCH_VERSION_KEY
from cw.attention_watch import LATCH_INPUT_TYPES, Latch
from cw.events import advance_cursor, prune_events, record_event
from cw.events_follow import save_cursor_record
from cw.models import (
    DevQueueStore,
    OperatorChannelForward,
    OrchestratorEvent,
    OrchestratorEventType,
    QueueItemStatus,
)
from cw.operator_attention import (
    PENDING_STUCK_EVENT,
    EventCommands,
    PendingStuckScanner,
    StuckPush,
    StuckScanWorker,
    bridge_read_types,
    build_stuck_notification,
    latch_extra,
    load_latch,
    request_stuck_scan,
)
from cw.stuck_pending import PendingBlock, PendingProbe
from tests import _lock_invariants as lock_invariants
from tests._shared import operator_channel_fixtures
from tests._ticket_view_helpers import make_task

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import TicketTask
    from cw.models.ticket_view import TicketView

pytestmark = pytest.mark.usefixtures("tmp_events_dir", "operator_channel_state")

_CONSUMER = "operator-attention-test"
_NA = OrchestratorEventType.SESSION_NEEDS_ATTENTION
_NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
_BLOCK = PendingBlock(code="lane_paused", detail="lane x is paused", command="cw x")


def _page(ticket: str = "T-1", client: str = "acme") -> OrchestratorEvent:
    return record_event(
        _NA, {"client": client, "ticket_id": ticket, "paused_status": "blocked"}
    )


def _latched(event: OrchestratorEvent) -> Latch:
    latch = Latch()
    assert latch.admit(event)
    return latch


# --- read set and latch persistence --------------------------------------------


def test_bridge_read_types_adds_latch_input_types() -> None:
    forward = OperatorChannelForward(event_types=frozenset({_NA}))
    assert bridge_read_types(forward) == forward.event_types | LATCH_INPUT_TYPES
    assert OrchestratorEventType.SESSION_LIVENESS_CHANGED in LATCH_INPUT_TYPES


def test_latch_extra_carries_version() -> None:
    latch = _latched(_page())
    assert latch_extra(latch) == {
        "latch": latch.to_dict(),
        LATCH_VERSION_KEY: LATCH_VERSION,
    }


def test_load_latch_round_trips() -> None:
    event = _page()
    save_cursor_record(_CONSUMER, event.id, latch_extra(_latched(event)))
    assert load_latch(_CONSUMER).admit(event) is False


def test_load_latch_without_record_is_empty() -> None:
    assert load_latch(_CONSUMER).to_dict() == {}


def test_load_latch_plain_cursor_file_is_empty() -> None:
    event = _page()
    advance_cursor(_CONSUMER, event.id)
    assert load_latch(_CONSUMER).to_dict() == {}


def test_load_latch_wrong_version_is_empty() -> None:
    event = _page()
    extra = {"latch": _latched(event).to_dict(), LATCH_VERSION_KEY: 1}
    save_cursor_record(_CONSUMER, event.id, extra)
    assert load_latch(_CONSUMER).to_dict() == {}


def test_load_latch_cursor_missing_from_inbox_is_empty(
    caplog: pytest.LogCaptureFixture,
) -> None:
    event = _page()
    _page("T-2")
    save_cursor_record(_CONSUMER, event.id, latch_extra(_latched(event)))
    prune_events(keep=1)

    with caplog.at_level(logging.WARNING):
        assert load_latch(_CONSUMER).to_dict() == {}
    assert "no longer in the inbox" in caplog.text


# --- next commands ---------------------------------------------------------------


def test_event_commands_cache_one_row_index_per_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[object, object, object]] = []

    def spy(
        event: OrchestratorEvent, rows: object, state: object, sources: object
    ) -> str:
        seen.append((rows, state, sources))
        return "cmd"

    monkeypatch.setattr("cw.operator_attention.next_command_for_event", spy)
    commands = EventCommands(DevQueueStore(tasks=[]))

    assert commands.command(_page("T-1", "acme")) == "cmd"
    assert commands.command(_page("T-2", "acme")) == "cmd"
    assert commands.command(_page("T-1", "beta")) == "cmd"

    rows = [entry[0] for entry in seen]
    assert rows[0] is rows[1]
    assert rows[0] is not rows[2]
    assert all(entry[1] is seen[0][1] for entry in seen)
    assert all(entry[2] is seen[0][2] for entry in seen)


def test_event_commands_without_client_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    def next_command(*args: object) -> str:
        calls.append(args)
        return "cmd"

    monkeypatch.setattr("cw.operator_attention.next_command_for_event", next_command)
    event = record_event(_NA, {"ticket_id": "T-1"})

    assert EventCommands(DevQueueStore(tasks=[])).command(event) is None
    assert calls == []


def test_event_commands_error_is_none_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*_args: object) -> str:
        msg = "broken"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.operator_attention.next_command_for_event", boom)

    with caplog.at_level(logging.ERROR):
        assert EventCommands(DevQueueStore(tasks=[])).command(_page()) is None
    assert "next-command" in caplog.text


def test_event_commands_reads_state_once(monkeypatch: pytest.MonkeyPatch) -> None:
    loads: list[int] = []
    real = __import__("cw.attention_stream", fromlist=["load_state"]).load_state

    def counting() -> object:
        loads.append(1)
        return real()

    monkeypatch.setattr("cw.attention_stream.load_state", counting)
    store = DevQueueStore(
        tasks=[
            make_task(ticket_id="T-1", status=QueueItemStatus.PENDING),
            make_task(ticket_id="T-2", status=QueueItemStatus.PENDING),
        ]
    )
    commands = EventCommands(store)
    commands.command(_page("T-1"))
    commands.command(_page("T-2"))

    assert loads == [1]


# --- the stuck scanner -----------------------------------------------------------


def _probe(
    ticket: str, client: str = "acme", block: PendingBlock | None = _BLOCK
) -> PendingProbe:
    view = SimpleNamespace(ticket_id=ticket, client=client, lane="default")
    return PendingProbe(view=cast("TicketView", view), block=block)


def _fake_scan(
    monkeypatch: pytest.MonkeyPatch, probes: list[list[PendingProbe]]
) -> None:
    batches = iter(probes)
    monkeypatch.setattr(
        "cw.operator_attention.scan_pending", lambda *_a, **_kw: next(batches)
    )


def _pending(ticket: str = "T-1", client: str = "acme") -> TicketTask:
    return make_task(ticket_id=ticket, client=client, status=QueueItemStatus.PENDING)


def _notes(pushes: list[StuckPush]) -> list[dict[str, Any]]:
    return [push.notification for push in pushes]


def test_scanner_due_once_per_interval() -> None:
    scanner = PendingStuckScanner(threshold_seconds=60.0, interval=30.0)
    assert scanner.due(0.0) is True
    assert scanner.due(10.0) is False
    assert scanner.due(29.9) is False
    assert scanner.due(30.0) is True


def test_scanner_fires_once_after_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scan(monkeypatch, [[_probe("T-1")]] * 3)
    scanner = PendingStuckScanner(threshold_seconds=60.0)
    rows = [_pending()]

    assert scanner.scan(rows, at=0.0, now=_NOW) == []
    (fired,) = _notes(scanner.scan(rows, at=60.0, now=_NOW))
    assert scanner.scan(rows, at=120.0, now=_NOW) == []
    assert json.loads(fired["message"])["pending_minutes"] == 1


def test_scanner_tracks_clients_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same ticket id under another client starts its own timer."""
    _fake_scan(
        monkeypatch,
        [
            [_probe("T-1", "acme")],
            [_probe("T-1", "acme"), _probe("T-1", "beta")],
            [_probe("T-1", "acme"), _probe("T-1", "beta")],
            [_probe("T-1", "acme"), _probe("T-1", "beta")],
        ],
    )
    scanner = PendingStuckScanner(threshold_seconds=60.0)
    rows = [_pending("T-1", "acme"), _pending("T-1", "beta")]

    scanner.scan(rows, at=0.0, now=_NOW)
    scanner.scan(rows, at=30.0, now=_NOW)
    first = _notes(scanner.scan(rows, at=60.0, now=_NOW))
    second = _notes(scanner.scan(rows, at=90.0, now=_NOW))

    assert [json.loads(n["message"])["client"] for n in first] == ["acme"]
    assert [json.loads(n["message"])["client"] for n in second] == ["beta"]


def test_scanner_code_change_rearms(monkeypatch: pytest.MonkeyPatch) -> None:
    other = _BLOCK._replace(code="ssh_key_gate")
    _fake_scan(
        monkeypatch,
        [
            [_probe("T-1")],
            [_probe("T-1")],
            [_probe("T-1", block=other)],
            [_probe("T-1", block=other)],
        ],
    )
    scanner = PendingStuckScanner(threshold_seconds=60.0)
    rows = [_pending()]

    scanner.scan(rows, at=0.0, now=_NOW)
    assert len(scanner.scan(rows, at=60.0, now=_NOW)) == 1
    assert scanner.scan(rows, at=70.0, now=_NOW) == []
    (fired,) = _notes(scanner.scan(rows, at=130.0, now=_NOW))
    assert json.loads(fired["message"])["code"] == "ssh_key_gate"


def test_scanner_forgets_row_leaving_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scan(monkeypatch, [[_probe("T-1")]] * 3)
    scanner = PendingStuckScanner(threshold_seconds=60.0)

    scanner.scan([_pending()], at=0.0, now=_NOW)
    assert scanner.scan([], at=30.0, now=_NOW) == []
    assert scanner.scan([_pending()], at=60.0, now=_NOW) == []
    assert scanner.scan([_pending()], at=90.0, now=_NOW) == []


def test_scanner_forgets_departed_row_while_others_stay_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that left a non-empty queue pages again when it returns."""
    both = [_probe("T-1"), _probe("T-2")]
    _fake_scan(monkeypatch, [both, both, [_probe("T-2")], both, both])
    scanner = PendingStuckScanner(threshold_seconds=60.0)
    rows = [_pending("T-1"), _pending("T-2")]

    def fired_ids(tasks: list[TicketTask], at: float) -> list[str]:
        pushes = scanner.scan(tasks, at=at, now=_NOW)
        return [json.loads(n["message"])["ticket_id"] for n in _notes(pushes)]

    assert fired_ids(rows, 0.0) == []
    assert fired_ids(rows, 60.0) == ["T-1", "T-2"]
    assert fired_ids([_pending("T-2")], 90.0) == []
    assert fired_ids(rows, 120.0) == []
    assert fired_ids(rows, 180.0) == ["T-1"]


def test_scanner_none_block_never_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_scan(monkeypatch, [[_probe("T-1", block=None)]] * 2)
    scanner = PendingStuckScanner(threshold_seconds=60.0)

    scanner.scan([_pending()], at=0.0, now=_NOW)
    assert scanner.scan([_pending()], at=600.0, now=_NOW) == []


def test_scanner_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(rows: object, *, now: datetime) -> list[PendingProbe]:
        msg = "scan broke"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.operator_attention.scan_pending", boom)

    with pytest.raises(RuntimeError, match="scan broke"):
        PendingStuckScanner().scan([_pending()], at=0.0, now=_NOW)


def test_scanner_pairs_each_push_with_its_tracker_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_scan(monkeypatch, [[_probe("T-1", "acme")]] * 2)
    scanner = PendingStuckScanner(threshold_seconds=60.0)

    scanner.scan([_pending()], at=0.0, now=_NOW)
    (push,) = scanner.scan([_pending()], at=60.0, now=_NOW)

    assert push.key == "acme|T-1"
    assert json.loads(push.notification["message"])["ticket_id"] == "T-1"


def test_scanner_rearm_pushes_again_next_scan_without_new_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_scan(monkeypatch, [[_probe("T-1")]] * 3)
    scanner = PendingStuckScanner(threshold_seconds=60.0)
    rows = [_pending()]

    scanner.scan(rows, at=0.0, now=_NOW)
    (push,) = scanner.scan(rows, at=60.0, now=_NOW)
    scanner.rearm(push.key)

    (again,) = scanner.scan(rows, at=70.0, now=_NOW)
    assert again.key == push.key


# --- the worker: a failed delivery is retried, never lost -----------------------------


def _drive_worker(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    deliver: Callable[[dict[str, Any]], None],
) -> Callable[[float], None]:
    """A worker over two stuck rows; the returned callable runs one scan at *at*."""
    both = [_probe("T-1"), _probe("T-2")]
    _fake_scan(monkeypatch, [both] * 3)
    rows = [_pending("T-1"), _pending("T-2")]
    monkeypatch.setattr(
        "cw.operator_attention.load_dev_queue", lambda: SimpleNamespace(tasks=rows)
    )
    worker = StuckScanWorker(PendingStuckScanner(threshold_seconds=60.0), deliver)
    request.addfinalizer(worker.stop)

    def scan_at(at: float) -> None:
        assert worker.submit(at, _NOW)
        assert worker.wait_idle()

    return scan_at


def test_worker_failed_delivery_does_not_drop_the_rest_and_is_retried(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    caplog: pytest.LogCaptureFixture,
) -> None:
    delivered: list[str] = []
    failures = [True]

    def deliver(notification: dict[str, Any]) -> None:
        ticket = json.loads(notification["message"])["ticket_id"]
        if ticket == "T-1" and failures:
            failures.pop()
            msg = "events file unwritable"
            raise OSError(msg)
        delivered.append(ticket)

    scan_at = _drive_worker(monkeypatch, request, deliver)

    scan_at(0.0)
    with caplog.at_level(logging.ERROR, logger="cw.operator_attention"):
        scan_at(60.0)
    assert delivered == ["T-2"]
    assert "operator stuck-push delivery failed: acme|T-1" in caplog.text

    scan_at(70.0)
    assert delivered == ["T-2", "T-1"]

    scan_at(80.0)
    assert delivered == ["T-2", "T-1"]


# --- the worker: stopping it, and the suite's teardown (#4554) ------------------------


def _scan_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "operator-stuck-scan"]


def _idle_worker() -> StuckScanWorker:
    return StuckScanWorker(PendingStuckScanner(), lambda _notification: None)


def _gate_queue_read(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Hold every scan in its queue read until the returned event is set."""
    release = threading.Event()

    def load() -> SimpleNamespace:
        assert release.wait(5.0)
        return SimpleNamespace(tasks=[])

    monkeypatch.setattr("cw.operator_attention.load_dev_queue", load)
    return release


def test_worker_stop_joins_the_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    crashes: list[object] = []
    monkeypatch.setattr(threading, "excepthook", crashes.append)
    worker = _idle_worker()
    assert worker.submit(0.0, _NOW)

    assert worker.stop()

    assert _scan_threads() == []
    assert crashes == []


def test_worker_stop_before_first_submit_returns_true() -> None:
    assert _idle_worker().stop()


def test_worker_stop_reports_a_scan_that_outlives_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = _gate_queue_read(monkeypatch)
    worker = _idle_worker()
    assert worker.submit(0.0, _NOW)

    assert not worker.stop(timeout=0.01)

    release.set()
    assert worker.stop()
    assert _scan_threads() == []
    # The refused stop left no sentinel behind: the worker is still usable.
    assert worker.submit(1.0, _NOW)
    assert worker.stop()


def test_worker_stop_reports_a_thread_that_outlives_the_join(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _idle_worker()
    assert worker.submit(0.0, _NOW)
    assert worker.wait_idle()
    (thread,) = _scan_threads()

    with monkeypatch.context() as patched:
        patched.setattr(thread, "is_alive", lambda: True)
        assert not worker.stop()

    thread.join(5.0)
    assert not thread.is_alive()


def test_worker_submit_after_stop_starts_a_new_thread() -> None:
    worker = _idle_worker()
    assert worker.submit(0.0, _NOW)
    (first,) = _scan_threads()
    assert worker.stop()

    assert worker.submit(1.0, _NOW)

    (second,) = _scan_threads()
    assert second is not first
    assert worker.stop()


def test_teardown_helper_joins_the_process_wide_stuck_scan() -> None:
    assert request_stuck_scan(0.0)

    operator_channel_fixtures.stop_stuck_scan_thread()

    assert _scan_threads() == []


def test_teardown_helper_fails_on_a_stray_worker_thread() -> None:
    stray = _idle_worker()
    assert stray.submit(0.0, _NOW)
    try:
        with pytest.raises(AssertionError, match="still alive"):
            operator_channel_fixtures.stop_stuck_scan_thread()
    finally:
        assert stray.stop()


def test_teardown_helper_is_a_no_op_without_the_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stray = _idle_worker()
    assert stray.submit(0.0, _NOW)
    try:
        with monkeypatch.context() as patched:
            patched.delitem(sys.modules, "cw.operator_attention")
            operator_channel_fixtures.stop_stuck_scan_thread()
    finally:
        assert stray.stop()


def test_stuck_scan_teardown_runs_before_the_lock_invariant_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The assertion runs at this test's teardown, inside ``_lock_invariants``.

    ``monkeypatch`` outlives both autouse fixtures, so the recorders are still in
    place when they tear down.
    """
    calls: list[str] = []
    stop = operator_channel_fixtures.stop_stuck_scan_thread
    finish = lock_invariants.finish

    def recording_stop() -> None:
        calls.append("stop")
        stop()

    def checking_finish(trace: lock_invariants.LockTrace, node: pytest.Item) -> None:
        finish(trace, node)
        assert calls == ["stop"], "stuck scan not joined before the lock check"

    monkeypatch.setattr(
        operator_channel_fixtures, "stop_stuck_scan_thread", recording_stop
    )
    monkeypatch.setattr(lock_invariants, "finish", checking_finish)


# --- the push envelope -------------------------------------------------------------


def test_build_stuck_notification_envelope() -> None:
    view = SimpleNamespace(ticket_id="T-7", client="acme", lane="fast")

    note = build_stuck_notification(
        cast("TicketView", view),
        _BLOCK,
        age_seconds=959.0,
        now=_NOW,
    )

    assert set(note) == {"notification_type", "message", "title"}
    assert note["notification_type"] == "cw-operator-event"
    assert note["title"] == "Operator: ticket T-7 pending 15m (lane_paused)"
    assert json.loads(note["message"]) == {
        "event": PENDING_STUCK_EVENT,
        "ticket_id": "T-7",
        "client": "acme",
        "lane": "fast",
        "code": "lane_paused",
        "detail": "lane x is paused",
        "pending_minutes": 15,
        "next_command": "cw x",
        "created_at": _NOW.isoformat(),
    }
