"""Operator-attention channel: filters the orchestrator event bus down to a

cw-operator SSE topic on the existing queue-events server (RFC 0008 W3, #1002).

Bridges two previously-separate event streams: the orchestrator inbox
(``cw.events``, ``~/.local/share/cw/events/inbox.jsonl``) and the queue-events
SSE channel (``cw_queue_events_server``, its own event-log files). This
module's append/subscribe/broadcast machinery is shared via
``EventBus`` (``cw.event_bus``, #1303), mirroring ``cw_queue_events_server``'s
and ``cw_pr_events_server``'s own migration onto the same core -- it still
owns its own subscriber registry and MCP route builder (``build_operator_routes``),
just backed by the shared bus rather than a hand-duplicated copy.
"""

from __future__ import annotations

import json
import logging
import queue
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from cw.dev_queue.dispositions import HOLD_DISPOSITIONS
from cw.event_bus import EventBus
from cw.models import (
    LivenessBucket,
    OperatorChannelForward,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
)
from cw.models.enums import WATCHED_TYPES

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.routing import BaseRoute

    from cw.attention_watch import Latch
    from cw.models import DevQueueStore, TicketTask
    from cw.subscription_registry import Connection, SubscriptionRegistry

logger = logging.getLogger(__name__)

_NOTIFICATION_TYPE = "cw-operator-event"
_OPERATOR_BRIDGE_CONSUMER = "operator-channel-bridge"
_OPERATOR_EVENTS_FILE = "operator-channel-events.jsonl"

# LivenessBucket has no built-in ordering (closed StrEnum) -- this ladder lets
# _admits compare a session.liveness_changed event's new_bucket against the
# configured floor (OperatorChannelForward.liveness_min_bucket).
_LIVENESS_BUCKET_ORDER: list[LivenessBucket] = [
    LivenessBucket.LIVE,
    LivenessBucket.STALE_15M,
    LivenessBucket.STALE_30M,
    LivenessBucket.STALE_45M,
]


# The generic append/subscribe/broadcast machinery lives in EventBus
# (src/cw/event_bus.py, #1303). We bind the historic underscored module-level
# names to the bus's PUBLIC attributes/methods so every existing import site
# and every test that pokes _lock / _event_offset in place keeps working. These
# are plain public-attribute reads (the bus side is not underscore-prefixed),
# so they do not trip ruff's SLF001. Live-only delivery (#3972): no cursors.
_bus = EventBus(
    events_file=_OPERATOR_EVENTS_FILE,
    log_label="operator-events",
)

_lock = _bus.lock
_subscribers = _bus.subscribers
_file_lock = _bus.file_lock
_event_offset = _bus.event_offset

subscribe = _bus.subscribe
unsubscribe = _bus.unsubscribe
broadcast = _bus.broadcast
_append_event = _bus.append_event
_read_events_from_offset = _bus.read_events_from_offset
_load_offset_from_file = _bus.load_offset_from_file


def _admits(event: OrchestratorEvent, forward: OperatorChannelForward) -> bool:
    """Return True if *event* passes the operator-channel forward-set filter.

    ``event_types`` gates membership; task.transition and
    session.liveness_changed additionally apply their own sub-condition
    (new_status / new_bucket) on top of that gate. Every other admitted type
    forwards unconditionally once it is in ``event_types``.
    """
    if event.type not in forward.event_types:
        return False
    if event.type == OrchestratorEventType.TASK_TRANSITION:
        new_status = event.payload.get("new_status")
        return new_status in {s.value for s in forward.task_transition_statuses}
    if event.type == OrchestratorEventType.SESSION_LIVENESS_CHANGED:
        new_bucket = event.payload.get("new_bucket")
        if not isinstance(new_bucket, str):
            return False
        try:
            bucket = LivenessBucket(new_bucket)
        except ValueError:
            return False
        return _LIVENESS_BUCKET_ORDER.index(bucket) >= _LIVENESS_BUCKET_ORDER.index(
            forward.liveness_min_bucket
        )
    return True


def _build_operator_notification(
    event: OrchestratorEvent, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the SSE notification envelope for an admitted operator event.

    *extra* keys (``next_command`` on a watched type, #3976) go before the
    payload, so a payload key of the same name keeps its own value.
    """
    message = {
        "event": str(event.type),
        "id": event.id,
        "correlation_id": event.correlation_id,
        "created_at": event.created_at.isoformat(),
        **(extra or {}),
        **event.payload,
    }
    title = f"Operator: {str(event.type).replace('.', ' ')}"
    if event.correlation_id:
        title = f"{event.correlation_id}: {title}"
    return {
        "notification_type": _NOTIFICATION_TYPE,
        "message": json.dumps(message),
        "title": title,
    }


def _find_held_task(
    task_by_ticket: dict[tuple[str, str], TicketTask], event: OrchestratorEvent
) -> TicketTask | None:
    """Resolve the live ``TicketTask`` a ``session.needs_attention`` event is
    about, or ``None`` if it isn't about any known task (RFC 0011 A6, #1162).

    Joins via the event payload's ``ticket_id``/``client`` fields -- not
    ``payload["paused_status"]`` (a distinct, disjoint-namespace string; see
    ``AWAITING_OPERATOR_DISPOSITION``'s docstring). A fleet-wide event with no
    owning ticket (``ticket_id`` absent/None -- e.g. ``gh_availability_outage``)
    and a ticket_id with no matching row (resolved/deleted since) both
    correctly return None here, which the caller treats as "not held."
    """
    ticket_id = event.payload.get("ticket_id")
    client = event.payload.get("client")
    if not isinstance(ticket_id, str) or not isinstance(client, str):
        return None
    return task_by_ticket.get((ticket_id, client))


def _is_held(task: TicketTask) -> bool:
    """True iff *task* is parked in one of the digest-eligible hold classes."""
    return task.disposition in HOLD_DISPOSITIONS


def _in_delivery_window(config: OrchestratorConfig, now: datetime) -> bool:
    """True iff *now* falls inside the configured local-timezone digest
    delivery window (R12, #1162). DST-aware: resolves *now* into the
    configured IANA zone and compares local wall-clock hours, never a fixed
    UTC offset.
    """
    local_now = now.astimezone(ZoneInfo(config.attention_digest_window_tz))
    return (
        config.attention_digest_window_start_hour
        <= local_now.hour
        < config.attention_digest_window_end_hour
    )


def _digest_entry(task: TicketTask) -> dict[str, Any]:
    """Build one digest entry for *task* (the committed 3-key schema)."""
    return {
        "ticket_id": task.ticket_id,
        "client": task.client,
        "breadcrumbs": task.blocked_reason,
    }


def _peek_flushable_digest(
    store: DevQueueStore, config: OrchestratorConfig, now: datetime
) -> list[dict[str, Any]] | None:
    """Return the digest entries to flush now, or ``None`` if nothing should
    flush (RFC 0011 A6, #1162). Pure read -- does NOT mutate *store*; pair
    with :func:`_clear_digest_buffer` to actually clear the buffer markers
    once the caller has confirmed the broadcast succeeded (see
    ``poll_and_forward_operator_channel``'s broadcast-before-persist
    ordering).

    Re-derives the held set live from ``store.tasks`` at call time (R9) --
    never from stored events -- so a ticket resolved/deleted since it was
    buffered is excluded automatically (its
    ``attention_digest_buffered_at`` marker was already cleared by
    ``transition_task_status``'s unconditional-clear block). Returns ``None``
    when the delivery window is closed, nothing is currently buffered, or the
    most recently buffered arrival hasn't yet aged past the idle-drain floor
    -- the debounce is anchored to the NEWEST arrival, not the oldest, so a
    fresh held park arriving mid-batch pushes the flush back out and gives it
    a chance to land in the same digest (R5).
    """
    if not _in_delivery_window(config, now):
        return None
    buffered: list[tuple[TicketTask, datetime]] = []
    for task in store.tasks:
        arrival = task.attention_digest_buffered_at
        if arrival is not None and _is_held(task):
            buffered.append((task, arrival))
    if not buffered:
        return None
    newest_arrival = max(arrival for _, arrival in buffered)
    idle_elapsed = (now - newest_arrival).total_seconds()
    if idle_elapsed < config.attention_digest_idle_floor_seconds:
        return None
    return [_digest_entry(task) for task, _ in buffered]


def _clear_digest_buffer(
    store: DevQueueStore, ticket_keys: set[tuple[str, str]]
) -> None:
    """Clear ``attention_digest_buffered_at`` on every task in *store* whose
    ``(ticket_id, client)`` is in *ticket_keys* (RFC 0011 A6, #1162).

    Called with a freshly-loaded *store* AFTER a digest broadcast has already
    gone out, per :func:`poll_and_forward_operator_channel`'s
    broadcast-before-persist ordering -- a crash before this runs just means
    the same tickets flush again (harmless duplicate) instead of a digest that
    never reaches the channel log (R8). Delivery to a session is not covered:
    the channel is live only (#3972).
    """
    for task in store.tasks:
        if (task.ticket_id, task.client) in ticket_keys:
            task.attention_digest_buffered_at = None


def _classify_event(
    event: OrchestratorEvent,
    task_by_ticket: dict[tuple[str, str], TicketTask],
    now: datetime,
) -> bool | None:
    """Classify one already-``_admits``-passed event (RFC 0011 A6, #1162).

    Returns ``True`` if the event was buffered and its marker was newly
    stamped (the store changed), ``False`` if it was buffered but already had
    a marker set (idempotent no-op, no change), or ``None`` if the event
    should be forwarded immediately instead -- either it isn't a
    ``session.needs_attention`` event, or it is but doesn't resolve to a
    currently-held task (no matching row, or a row not in
    ``HOLD_DISPOSITIONS``).
    """
    if event.type != OrchestratorEventType.SESSION_NEEDS_ATTENTION:
        return None
    held_task = _find_held_task(task_by_ticket, event)
    if held_task is None or not _is_held(held_task):
        return None
    if held_task.attention_digest_buffered_at is None:
        held_task.attention_digest_buffered_at = now
        return True
    return False


def _build_operator_digest_notification(
    entries: list[dict[str, Any]], now: datetime
) -> dict[str, Any]:
    """Build the SSE notification envelope for a flushed digest (#1162).

    Sibling to ``_build_operator_notification``, but sources its inner
    ``message`` from a live entries list rather than a stored
    ``OrchestratorEvent`` -- there is no such event (R9: ephemeral, never
    persisted), so ``id``/``correlation_id`` are deliberately omitted rather
    than attributed to any one ticket.
    """
    message = {
        "event": "session.needs_attention.digest",
        "digest": True,
        "count": len(entries),
        "created_at": now.isoformat(),
        "entries": entries,
    }
    from cw.subscription_matching import digest_title

    title = digest_title(len(entries))
    return {
        "notification_type": _NOTIFICATION_TYPE,
        "message": json.dumps(message),
        "title": title,
    }


def _passes_latch(
    event: OrchestratorEvent, forward: OperatorChannelForward, latch: Latch
) -> bool:
    """Apply *event* to *latch*, then decide whether it may forward (#3976).

    Every read event runs ``latch.clear`` first (a clear type, or a
    non-surfaced liveness bucket, resolves keys). ``_admits`` stays the
    forward gate (R2). Only a watched type that is not itself a clear is
    repeat-suppressed by ``latch.admit``, as the watch does -- and only when a
    clear event could resolve its key
    (:func:`cw.attention_watch.can_be_cleared`).

    Why: R2 says nothing the channel forwarded before #3976 may be lost. A
    page no clear event can resolve (the client-less gh-availability outage
    page, or a client-bearing page with neither ticket nor lane such as
    ``host_tmp_exhausted``, ``freshness_gate_blocked`` or an unprefixed
    session's liveness page) would be latched once and then hide every later
    episode, so the latch never applies to it.
    """
    from cw.attention_watch import can_be_cleared

    cleared = latch.clear(event)
    if not _admits(event, forward):
        return False
    return (
        event.type not in WATCHED_TYPES
        or cleared
        or not can_be_cleared(event)
        or latch.admit(event)
    )


def _select_forwardable(
    events: list[OrchestratorEvent],
    forward: OperatorChannelForward,
    latch: Latch,
    task_by_ticket: dict[tuple[str, str], TicketTask],
    now: datetime,
) -> tuple[list[OrchestratorEvent], bool]:
    """``(events to forward now, store changed)`` for one read batch.

    Events are applied in inbox order: latch, forward filter, then the digest
    classify step, so a held repeat is dropped before it reaches the digest.
    """
    to_forward: list[OrchestratorEvent] = []
    changed = False
    for event in events:
        if not _passes_latch(event, forward, latch):
            continue
        classified = _classify_event(event, task_by_ticket, now)
        if classified is None:
            to_forward.append(event)
        elif classified:
            changed = True
    return to_forward, changed


def _start_stuck_scan(clock: Callable[[], float]) -> None:
    """Hand the stuck-pending scan to its worker thread if due; never raises.

    The scan itself (and the ``task.pending_stuck`` broadcast) runs off this
    thread, so the poller tick never waits on it (#3976).
    """
    from cw.operator_attention import request_stuck_scan

    try:
        request_stuck_scan(clock())
    except Exception:
        logger.exception("operator stuck-scan error")


def poll_and_forward_operator_channel(
    config: OrchestratorConfig, *, clock: Callable[[], float] = time.monotonic
) -> None:
    """Read new orchestrator-bus events, filter, and forward to the operator channel.

    Called once per queue-events poller tick (``cw_queue_events_server._poller_tick``),
    outside ``_file_lock``, in its own try/except.  Advances the
    ``operator-channel-bridge`` consumer cursor past ALL read events regardless
    of whether each individually passed ``_admits`` -- the established
    orchestrator-bus consumer idiom (``dispatch.py``/``orchestrate.py``): a
    dropped event must never be re-scanned on the next tick.

    Parity with ``cw orchestrate watch`` (#3976, :mod:`cw.operator_attention`):
    the read set adds the watch's latch inputs, a watched type is
    repeat-suppressed by the watch's latch (saved in the cursor record, and
    dropped when the saved cursor event left the inbox), a forwarded watched
    event carries the row's ``next_command``, and a stuck-pending scan (at
    most every 30 s, clock = *clock*) pushes ``task.pending_stuck``. The scan
    takes seconds on a large queue, so it runs on its own worker thread and
    this call never waits for it. It is handed over last, after the cursor
    save, in its own try/except, so it can never cause re-forwarding.

    RFC 0011 A6 (#1162): an admitted ``session.needs_attention`` event whose
    ticket is currently held (``HOLD_DISPOSITIONS``) is buffered onto that
    task's ``attention_digest_buffered_at`` instead of forwarded immediately;
    every other admitted event (including a non-held/ticketless
    ``session.needs_attention``) forwards exactly as before, unbatched. Every
    ``broadcast()`` call happens AFTER its ``dev_queue_lock()`` scope has
    released: forwarding has no dependency on dev-queue store state, so it
    must not serialize behind the same lock dispatch/reconcile contend for.

    The digest-flush path additionally broadcasts BEFORE persisting the
    cleared buffer markers (two short lock scopes, one before and one after
    the broadcast) rather than the single-scope save-then-broadcast order a
    naive read/mutate/save/broadcast sequence would produce: if the process
    crashes between persisting "flushed" and actually broadcasting it, R9's
    live re-derivation would find nothing buffered on the next tick and the
    digest would be silently lost forever. Broadcast-then-persist means the
    same crash instead produces a harmless duplicate digest on the next tick
    (R8: never lose a held ticket's attention signal before it is in the channel
    log). Delivery to a session is not covered: with none connected the digest
    is not pushed later (#3972), and the held row stays in the dev queue. The
    cursor is only advanced when there were events to advance past.
    """
    from cw.dev_queue.storage import dev_queue_lock, load_dev_queue, save_dev_queue
    from cw.events import read_events
    from cw.events_follow import save_cursor_record
    from cw.operator_attention import (
        EventCommands,
        bridge_read_types,
        latch_extra,
        load_latch,
    )

    forward = config.operator_channel_forward
    events = read_events(
        consumer=_OPERATOR_BRIDGE_CONSUMER,
        event_types=list(bridge_read_types(forward)),
    )
    latch = load_latch(_OPERATOR_BRIDGE_CONSUMER) if events else None
    now = datetime.now(UTC)
    to_forward: list[OrchestratorEvent] = []
    with dev_queue_lock():
        store = load_dev_queue()
        changed = False
        if latch is not None:
            task_by_ticket = {
                (task.ticket_id, task.client): task for task in store.tasks
            }
            to_forward, changed = _select_forwardable(
                events, forward, latch, task_by_ticket, now
            )
        if changed:
            save_dev_queue(store)
        digest_entries = _peek_flushable_digest(store, config, now)
    commands = EventCommands(store)
    for event in to_forward:
        extra = (
            {"next_command": commands.command(event)}
            if event.type in WATCHED_TYPES
            else None
        )
        broadcast(_build_operator_notification(event, extra))
    if digest_entries is not None:
        broadcast(_build_operator_digest_notification(digest_entries, now))
        ticket_keys = {(e["ticket_id"], e["client"]) for e in digest_entries}
        with dev_queue_lock():
            fresh_store = load_dev_queue()
            _clear_digest_buffer(fresh_store, ticket_keys)
            save_dev_queue(fresh_store)
    if latch is not None:
        save_cursor_record(_OPERATOR_BRIDGE_CONSUMER, events[-1].id, latch_extra(latch))
    _start_stuck_scan(clock)


_event_offset[0] = _load_offset_from_file()


def _load_store_for_shaping(connection: Connection) -> DevQueueStore:
    """The dev queue, or an empty store when it cannot be read.

    An empty store leaves a ticket's lane unknown, so the watch rule fails
    open inside the connection's client only; the client filter still holds
    (ARCHITECTURE.md §7 principle 12).
    """
    from cw.dev_queue.storage import load_dev_queue
    from cw.exceptions import CwError
    from cw.models import DevQueueStore

    try:
        return load_dev_queue()
    except (CwError, OSError, ValueError):
        logger.warning(
            "cw-operator: dev queue unreadable while shaping for %s (client %r); "
            "lanes are unknown for this record",
            connection.short_id,
            connection.client,
            exc_info=True,
        )
        return DevQueueStore()


def shape_queued(
    notification: dict[str, Any],
    connection_id: str,
    token: int,
    registry: SubscriptionRegistry,
) -> dict[str, Any] | None:
    """The record *connection_id* is sent for *notification*, or None to skip.

    The per-record guard (#3975 shape): a shaping failure is logged and the
    record is skipped, never sent unshaped, because an unshaped record could
    cross clients. The connection and its registry entry stay. Blocking (it
    reads the dev queue), so the drain calls it on a worker thread.
    """
    from cw.subscription_matching import shape_record

    connection = registry.get(connection_id)
    if connection is None or connection.token != token or connection.client is None:
        return None
    try:
        store = _load_store_for_shaping(connection)
        return shape_record(notification, connection, registry.snapshot(), store)
    except Exception:
        logger.exception(
            "cw-operator: skipping a record that could not be shaped for %s "
            "(client %r)",
            connection.short_id,
            connection.client,
        )
        return None


def _connection_id_of(scope: Any) -> str | None:
    """The ``connection_id`` query parameter; present-but-blank is ``""``."""
    from urllib.parse import parse_qs

    raw = scope.get("query_string", b"")
    query = parse_qs(raw.decode("latin-1"), keep_blank_values=True)
    values = query.get("connection_id")
    return values[0] if values else None


def _disconnect(registry: SubscriptionRegistry, connection_id: str, token: int) -> None:
    """Remove a registry connection when its route ends, and log it."""
    removed = registry.disconnect(connection_id, token)
    if removed is not None:
        logger.info(
            "cw-operator: connection %s closed (client %r, %d mark(s))",
            removed.short_id,
            removed.client,
            len(removed.marks),
        )


def build_operator_routes(registry: SubscriptionRegistry) -> list[BaseRoute]:
    """Build the two cw-operator Starlette routes for ``make_app()``.

    Instantiates its OWN MCP ``Server("cw-operator")`` + ``SseServerTransport``
    -- never reuses ``cw_queue_events_server``'s ``mcp_server``/``sse``
    instances, which would make agent-side ``<channel source="cw-operator">``
    injection silently resolve against the wrong server name. The returned
    routes must be PREPENDED before ``cw_queue_events_server.make_app()``'s
    own mounts -- Starlette resolves routes by first match, and
    ``Mount("/sse", ...)`` would otherwise prefix-swallow ``/sse/operator``.
    See GitHub #1002.

    A connection that sends ``?connection_id=`` (the cw-operator proxy, #3979)
    gets a *registry* entry with an empty scope before the endpoint frame. Its
    records are held until its first scope PUT is answered, then shaped per
    connection (:func:`shape_queued`). One without the parameter (an older
    proxy, the continuity adapter) receives every record, as before. The
    route ends, and the entry is removed, when the MCP session ends.
    """
    import anyio
    from mcp.server import Server
    from mcp.server.sse import SseServerTransport
    from starlette.routing import Mount

    from cw._events_channel_base import build_server_notification
    from cw._sse_util import _send_or_close

    mcp_server: Server[None] = Server("cw-operator")
    sse = SseServerTransport("/messages/operator")

    async def _next_record(
        q: queue.SimpleQueue[dict[str, Any]],
        connection_id: str | None,
        token: int,
    ) -> dict[str, Any] | None:
        """The next record to send, None to skip one; holds until registered."""
        if connection_id is not None and registry.awaiting_registration(
            connection_id, token
        ):
            await anyio.sleep(0.05)
            return None
        try:
            notification = q.get_nowait()
        except queue.Empty:
            await anyio.sleep(0.05)
            return None
        if connection_id is None:
            return notification
        shaped: dict[str, Any] | None = await anyio.to_thread.run_sync(
            shape_queued, notification, connection_id, token, registry
        )
        return shaped

    async def _sse_asgi(scope: Any, receive: Any, send: Any) -> None:
        connection_id = _connection_id_of(scope)
        token = 0
        # Live only (#3972). Register before announcing the endpoint so a
        # reconnecting operator can safely reconcile after the handshake.
        q = subscribe()
        if connection_id is not None:
            token = registry.connect(connection_id)
            logger.info("cw-operator: connection %s opened", connection_id[:8])
        try:
            async with sse.connect_sse(scope, receive, send) as streams:
                read_stream, write_stream = streams
                async with anyio.create_task_group() as tg:

                    async def _serve() -> None:
                        await mcp_server.run(
                            read_stream,
                            write_stream,
                            mcp_server.create_initialization_options(),
                        )
                        # The session ended (the client went): stop draining,
                        # or a connection sent nothing would never notice.
                        tg.cancel_scope.cancel()

                    async def _drain() -> None:
                        while True:
                            record = await _next_record(q, connection_id, token)
                            if record is None:
                                continue
                            session_msg = build_server_notification(
                                "cw-operator", record
                            )
                            if not await _send_or_close(write_stream, session_msg):
                                logger.debug("drain: peer stream closed, exiting")
                                tg.cancel_scope.cancel()
                                return

                    tg.start_soon(_serve)
                    tg.start_soon(_drain)
        finally:
            unsubscribe(q)
            if connection_id is not None:
                _disconnect(registry, connection_id, token)

    return [
        Mount("/sse/operator", app=_sse_asgi),
        Mount("/messages/operator", app=sse.handle_post_message),
    ]
