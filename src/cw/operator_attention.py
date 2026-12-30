"""The cw-operator channel's reuse of the attention watch (#3976).

Glue only: the operator channel bridge
(:func:`cw.cw_operator_events.poll_and_forward_operator_channel`) forwards
what ``cw orchestrate watch`` pages on, so it reuses the watch's classifier
(:data:`cw.models.enums.WATCHED_TYPES`), its latch
(:class:`cw.attention_watch.Latch`, :data:`cw.attention_watch.LATCH_INPUT_TYPES`,
:func:`cw.attention_stream.latch_from_extra` and
:func:`cw.attention_stream.latch_at_anchor`), its next-command resolver
(:func:`cw.attention_stream.next_command_for_event`) and its stuck-pending
scan (:func:`cw.stuck_pending.scan_pending`, :class:`cw.stuck_pending.
PendingTracker`). No rule or type list is defined here.

**Latch.** One latch, persisted in the bridge's cursor record ``extra`` with
the watch's version marker; dropped when the saved cursor event is no longer
in the inbox (pages may repeat, duplicates never loss).

**Stuck scan.** At most once per :data:`cw.attention_stream.STUCK_SCAN_SECONDS`,
on PENDING rows only (no ticket view is built when none is PENDING), with the
fixed :data:`cw.stuck_pending.STUCK_PENDING_MINUTES` threshold across every
client. The tracker is keyed ``client|ticket_id`` and runs on the caller's
monotonic clock, in process: a restart re-arms every timer. A row past the
threshold yields one ephemeral ``task.pending_stuck`` push (the digest's
envelope; never written to the inbox, never digest-buffered, live only).

The scan never runs on the queue-events poller thread: each PENDING row's
ticket view re-reads the whole dev queue and session state, so a scan costs
seconds on a large queue. :class:`StuckScanWorker` runs it on one dedicated
daemon thread, started on the first due scan. The poller only checks whether
a scan is due and hands the worker the clock reading; a scan still running
when the next is due is skipped, not queued. The scanner's next-scan time is
touched only by the poller, its tracker only by the worker.

Imported only inside ``poll_and_forward_operator_channel``, so the heavy
imports below never load with :mod:`cw.cw_operator_events`.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from cw.attention_stream import (
    LATCH_VERSION,
    LATCH_VERSION_KEY,
    STUCK_SCAN_SECONDS,
    latch_at_anchor,
    latch_from_extra,
    next_command_for_event,
)
from cw.attention_watch import LATCH_INPUT_TYPES, RowIndex
from cw.cw_operator_events import _NOTIFICATION_TYPE, broadcast
from cw.dev_queue import load_dev_queue
from cw.events_follow import load_cursor_record
from cw.models import QueueItemStatus
from cw.stuck_pending import (
    SECONDS_PER_MINUTE,
    STUCK_PENDING_MINUTES,
    PendingTracker,
    scan_pending,
)
from cw.ticket_view import ViewSources

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from cw.attention_watch import Latch
    from cw.models import (
        CwState,
        DevQueueStore,
        OperatorChannelForward,
        OrchestratorEvent,
        OrchestratorEventType,
        TicketTask,
    )
    from cw.models.ticket_view import TicketView
    from cw.stuck_pending import PendingBlock

logger = logging.getLogger(__name__)

PENDING_STUCK_EVENT = "task.pending_stuck"


def bridge_read_types(
    forward: OperatorChannelForward,
) -> frozenset[OrchestratorEventType]:
    """The types the bridge reads: what it forwards plus the latch's inputs.

    Types not in ``forward.event_types`` (the clear types, and liveness for its
    non-surfaced recovery) are read only to resolve the latch and are never
    broadcast.
    """
    return forward.event_types | LATCH_INPUT_TYPES


def load_latch(consumer: str) -> Latch:
    """*consumer*'s saved latch, or empty when absent or untrusted.

    A plain ``advance_cursor`` file (no ``extra``), a missing or different
    version marker, and a cursor event no longer in the inbox all give an
    empty latch.
    """
    record = load_cursor_record(consumer) or {}
    raw_extra = record.get("extra")
    extra: dict[str, object] = raw_extra if isinstance(raw_extra, dict) else {}
    cursor = record.get("cursor")
    anchor = cursor if isinstance(cursor, str) else None
    return latch_at_anchor(latch_from_extra(extra), anchor)


def latch_extra(latch: Latch) -> dict[str, object]:
    """The cursor-record ``extra`` that persists *latch* with its version."""
    return {"latch": latch.to_dict(), LATCH_VERSION_KEY: LATCH_VERSION}


class EventCommands:
    """Per-poll next-command resolver over one dev-queue snapshot.

    Caches one :class:`RowIndex` per payload client, one state load and one
    :class:`ViewSources`, as the watch does per poll. Unlocked reads only, so
    call it outside ``dev_queue_lock()``.
    """

    def __init__(self, store: DevQueueStore) -> None:
        self._store = store
        self._rows: dict[str, RowIndex] = {}
        self._state: list[CwState] = []
        self._sources = ViewSources()

    def command(self, event: OrchestratorEvent) -> str | None:
        """*event*'s row's first next command; None when it cannot be resolved.

        A resolver failure is logged and gives None: the push still goes out.
        """
        client = event.payload.get("client")
        if not isinstance(client, str) or not client:
            return None
        rows = self._rows.get(client)
        if rows is None:
            rows = self._rows[client] = RowIndex(self._store, client)
        try:
            return next_command_for_event(event, rows, self._state, self._sources)
        except Exception:
            logger.exception("operator next-command resolution failed for %s", event.id)
            return None


def build_stuck_notification(
    view: TicketView, block: PendingBlock, *, age_seconds: float, now: datetime
) -> dict[str, Any]:
    """The ``task.pending_stuck`` SSE envelope (the digest's three keys).

    Ephemeral, like the digest: there is no stored event, so no ``id`` or
    ``correlation_id``.
    """
    minutes = int(age_seconds // SECONDS_PER_MINUTE)
    message = {
        "event": PENDING_STUCK_EVENT,
        "ticket_id": view.ticket_id,
        "client": view.client,
        "lane": view.lane,
        "code": block.code,
        "detail": block.detail,
        "pending_minutes": minutes,
        "next_command": block.command,
        "created_at": now.isoformat(),
    }
    return {
        "notification_type": _NOTIFICATION_TYPE,
        "message": json.dumps(message),
        "title": f"Operator: ticket {view.ticket_id} pending {minutes}m ({block.code})",
    }


class StuckPush(NamedTuple):
    """One stuck-pending push and the tracker key that fired it.

    The key stays beside the payload (the SSE envelope's key set is pinned) so
    a failed delivery can re-arm exactly that row.
    """

    key: str
    notification: dict[str, Any]


class PendingStuckScanner:
    """The watch's stuck-pending scan, across every client, for the channel."""

    def __init__(
        self,
        threshold_seconds: float = STUCK_PENDING_MINUTES * SECONDS_PER_MINUTE,
        interval: float = STUCK_SCAN_SECONDS,
    ) -> None:
        self._tracker = PendingTracker(threshold_seconds)
        self._interval = interval
        self._next_scan: float | None = None

    def due(self, at: float) -> bool:
        """True (and the next scan scheduled) when a scan is due at monotonic *at*."""
        if self._next_scan is not None and at < self._next_scan:
            return False
        self._next_scan = at + self._interval
        return True

    def scan(
        self, tasks: Iterable[TicketTask], *, at: float, now: datetime
    ) -> list[StuckPush]:
        """``task.pending_stuck`` pushes for PENDING rows past the threshold.

        Each (client, ticket, code) fires once unless :meth:`rearm` is called
        for its key; *at* is monotonic seconds (the age clock) and *now* dates
        the pushes.
        """
        pending = [task for task in tasks if task.status == QueueItemStatus.PENDING]
        if not pending:
            self._tracker.retain(set())
            return []
        pushes: list[StuckPush] = []
        seen: set[str] = set()
        for probe in scan_pending(pending, now=now):
            key = f"{probe.view.client}|{probe.view.ticket_id}"
            seen.add(key)
            age = self._tracker.observe(key, probe.block, at)
            if age is not None and probe.block is not None:
                notification = build_stuck_notification(
                    probe.view, probe.block, age_seconds=age, now=now
                )
                pushes.append(StuckPush(key, notification))
        self._tracker.retain(seen)
        return pushes

    def rearm(self, key: str) -> None:
        """Push *key* again on the next scan: its last push was not delivered."""
        self._tracker.rearm(key)


_WORKER_NAME = "operator-stuck-scan"
_IDLE_WAIT_SECONDS = 5.0


class StuckScanWorker:
    """Runs :class:`PendingStuckScanner` scans on one dedicated daemon thread.

    The thread starts on the first accepted :meth:`submit` and lives until
    :meth:`stop`, which only tests call: in production it lasts for the
    process. At most one scan is in flight: :meth:`submit` while one is
    running (or handed over) is refused, so a slow scan is skipped, never
    queued behind itself. A scan failure, or a failing *deliver*, is logged
    with ``logger.exception`` and never ends the thread.
    """

    def __init__(
        self,
        scanner: PendingStuckScanner,
        deliver: Callable[[dict[str, Any]], None],
    ) -> None:
        self.scanner = scanner
        self._deliver = deliver
        self._lock = threading.Lock()
        self._idle = threading.Event()
        self._idle.set()
        self._jobs: queue.Queue[tuple[float, datetime] | None] = queue.Queue(maxsize=1)
        self._thread: threading.Thread | None = None

    def submit(self, at: float, now: datetime) -> bool:
        """Hand one scan to the worker; False when one is already in flight."""
        with self._lock:
            if not self._idle.is_set():
                return False
            self._idle.clear()
            self._jobs.put_nowait((at, now))
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._loop, name=_WORKER_NAME, daemon=True
                )
                self._thread.start()
        return True

    def wait_idle(self, timeout: float = _IDLE_WAIT_SECONDS) -> bool:
        """Block until no scan is in flight; False when *timeout* elapsed.

        A join hook for tests, so none has to sleep on the thread.
        """
        return self._idle.wait(timeout)

    def stop(self, timeout: float = _IDLE_WAIT_SECONDS) -> bool:
        """Join the thread; False when a scan or the thread outlived *timeout*."""
        if not self._idle.wait(timeout):
            return False
        with self._lock:
            thread = self._thread
            if thread is None:
                return True
            self._jobs.put(None)
            thread.join(timeout)
            if thread.is_alive():
                return False
            self._thread = None
        return True

    def _loop(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            at, now = job
            try:
                self._run(at, now)
            finally:
                self._idle.set()

    def _run(self, at: float, now: datetime) -> None:
        try:
            tasks = load_dev_queue().tasks
            pushes = self.scanner.scan(tasks, at=at, now=now)
        except Exception:
            logger.exception("operator stuck-scan error")
            return
        for push in pushes:
            try:
                self._deliver(push.notification)
            except Exception:
                # One failed push must not drop the rest of the scan, and its
                # row must page again next scan: duplicates, never loss.
                logger.exception("operator stuck-push delivery failed: %s", push.key)
                self.scanner.rearm(push.key)


_worker = StuckScanWorker(PendingStuckScanner(), broadcast)


def request_stuck_scan(at: float) -> bool:
    """Start the process-wide stuck scan when due; never waits for it.

    Called from the poller thread only (it owns the scanner's next-scan time).
    Returns True when a scan was handed to the worker. A due scan that finds
    the previous one still running is skipped until the next interval.
    """
    worker = _worker
    if not worker.scanner.due(at):
        return False
    return worker.submit(at, datetime.now(UTC))


def wait_for_stuck_scan(timeout: float = _IDLE_WAIT_SECONDS) -> bool:
    """Block until the process-wide worker has no scan in flight (test hook)."""
    return _worker.wait_idle(timeout)
