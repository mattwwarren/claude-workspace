"""Record-on-change for client-wide ``dispatch.tick`` events (#4026).

An idle dispatch loop recorded one identical ``dispatch.tick`` per client every
tick, and those ticks were most of the inbox. Every client-wide tick emitter
(``cw.dispatch.lanes`` and the five gate sites) now goes through
:func:`record_client_tick`, which appends the tick to the inbox unless it is
idle (:func:`is_idle_tick`) AND its JSON-normalised payload equals the last
tick seen for that client. Non-idle ticks always log, and the first idle tick
after any change differs from the stored payload, so every transition still
reaches the bus. Per-ticket ticks (with ``ticket_id``) do not come through
here and are untouched.

Several readers use the newest client-wide tick's ``created_at`` as a liveness
heartbeat (the watchdog, the ``cw dev-queue status`` and ticket-view stale
annotations, ``cw orchestrate status``). So every call also overwrites the
client's entry in the ``dispatch_client_ticks.json`` state-dir sidecar with the
tick's time and full payload, and :func:`with_snapshot_ticks` lets those readers
add the snapshot to the events they read as a synthetic, never-persisted tick.
The overlay covers only clients still in ``clients.yaml``: nothing ever removes a
sidecar entry, so a removed or renamed client's last tick would otherwise be fed
to the stale-loop watchdog forever. There is no age cutoff, because a dead loop's
last tick must keep alarming.

Failure modes: a missing or corrupt sidecar reads as empty, so the tick is
logged (fail-open). A tick is suppressed only once the refreshed snapshot that
stands in for it was written; if that write fails, the tick is logged instead,
so an unwritable sidecar can never freeze the log's liveness signal. The inbox
append of a logged tick happens before its snapshot write, so a failed append
raises as before and never advances the snapshot. A snapshot write lost after a
LOGGED tick marks the client unsynced for the life of the process, so its next
tick is logged rather than suppressed and the stored payload never outlives the
log's last tick. Only a process restart between the lost write and the next tick
can still leave a stale stored payload, which then suppresses at most idle ticks
equal to it until the next change; the overlay readers stay correct either way.
The read-modify-write is not locked: the dispatch singleton lock (#1362) makes a
second writer rare, and a lost update costs one extra logged tick.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, Field, TypeAdapter

from cw.atomic import atomic_write_text
from cw.config import load_clients, state_dir
from cw.events import record_event
from cw.exceptions import CwError
from cw.models import DispatchSkipReason, OrchestratorEvent, OrchestratorEventType
from cw.sidecar_status import read_sidecar, sidecar_path

if TYPE_CHECKING:
    from collections.abc import Mapping

_log = logging.getLogger("cw.tick_snapshot")

_SIDECAR_FILENAME = "dispatch_client_ticks.json"
_CLIENT_KEY = "client"
_TICKET_ID_KEY = "ticket_id"
_LAST_ERROR_KEY = "last_error"
# Counts that must all be zero for a tick to be idle.
_IDLE_ZERO_KEYS = ("claimed", "pending", "running", "occupied")

_PAYLOAD_ADAPTER: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])

# Clients whose stored payload may lag the last tick appended to the log: the
# snapshot write after a logged tick failed. Never suppress these. In-process
# state suffices because the dispatch singleton lock (#1362) means one writer.
_unsynced: set[str] = set()


class ClientTickRecord(BaseModel):
    """The last client-wide tick seen for one client."""

    seen_at: datetime
    payload: dict[str, Any]


class ClientTickStore(BaseModel):
    """The ``dispatch_client_ticks.json`` sidecar: client name to its last tick."""

    clients: dict[str, ClientTickRecord] = Field(default_factory=dict)


def read_client_ticks() -> ClientTickStore:
    """Return the snapshot store; empty when absent or unreadable (fail-open)."""
    return read_sidecar(_SIDECAR_FILENAME, ClientTickStore) or ClientTickStore()


def is_idle_tick(payload: Mapping[str, object]) -> bool:
    """True for a ``no_pending`` tick with nothing claimed, pending or running.

    A tick carrying ``last_error`` (a spawn failure) is never idle.
    """
    if payload.get("skip_reason") != DispatchSkipReason.NO_PENDING:
        return False
    if _LAST_ERROR_KEY in payload:
        return False
    return all(payload.get(key) == 0 for key in _IDLE_ZERO_KEYS)


def _normalise(payload: Mapping[str, object]) -> dict[str, Any]:
    """The payload as the inbox persists it (StrEnums become plain strings)."""
    normalised: dict[str, Any] = _PAYLOAD_ADAPTER.dump_python(
        dict(payload), mode="json"
    )
    return normalised


def _write_store(store: ClientTickStore) -> bool:
    """Persist *store* to the sidecar; True on success, False (logged) on OSError.

    Same write as :func:`cw.sidecar_status.write_sidecar`, but it reports the
    outcome: a tick may be suppressed only when the snapshot standing in for it
    was durably written.
    """
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            sidecar_path(_SIDECAR_FILENAME), store.model_dump_json(indent=2)
        )
    except OSError:
        _log.warning("could not write %s; continuing", _SIDECAR_FILENAME, exc_info=True)
        return False
    return True


def record_client_tick(payload: dict[str, object]) -> bool:
    """Record a client-wide ``dispatch.tick`` unless it repeats an idle one.

    Returns True when the tick was appended to the inbox, False when it was
    suppressed. A tick is suppressed only when the refreshed snapshot was
    written and the stored payload is known to match the last appended tick; if
    that write fails the tick is appended instead (fail-open), so the log keeps
    proving liveness. A payload with no string ``client`` is
    always logged and never snapshotted.
    """
    client = payload.get(_CLIENT_KEY)
    if not isinstance(client, str):
        record_event(OrchestratorEventType.DISPATCH_TICK, payload)
        return True
    normalised = _normalise(payload)
    store = read_client_ticks()
    previous = store.clients.get(client)
    suppress = (
        previous is not None
        and client not in _unsynced
        and is_idle_tick(normalised)
        and previous.payload == normalised
    )
    if suppress:
        store.clients[client] = ClientTickRecord(
            seen_at=datetime.now(UTC), payload=normalised
        )
        if _write_store(store):
            return False
    _append_and_snapshot(client, payload, normalised, store)
    return True


def _append_and_snapshot(
    client: str,
    payload: dict[str, object],
    normalised: dict[str, Any],
    store: ClientTickStore,
) -> None:
    """Append the tick to the inbox, then snapshot it and track sync state.

    A lost snapshot write leaves the stored payload behind the log, so the
    client is marked unsynced and its next tick is not suppressed; a write that
    lands puts it back in sync.
    """
    event = record_event(OrchestratorEventType.DISPATCH_TICK, payload)
    store.clients[client] = ClientTickRecord(
        seen_at=event.created_at, payload=normalised
    )
    if _write_store(store):
        _unsynced.discard(client)
    else:
        _unsynced.add(client)


def _newest_client_wide_tick(
    events: list[OrchestratorEvent],
) -> dict[object, datetime]:
    """Each client's newest client-wide ``dispatch.tick`` time in *events*.

    Keyed by the raw ``client`` value: a non-string one can never match a
    snapshot key, so it needs no filtering.
    """
    newest: dict[object, datetime] = {}
    for event in events:
        if event.type is not OrchestratorEventType.DISPATCH_TICK:
            continue
        if _TICKET_ID_KEY in event.payload:
            continue
        client = event.payload.get(_CLIENT_KEY)
        if client not in newest or event.created_at > newest[client]:
            newest[client] = event.created_at
    return newest


def _configured_client_names() -> set[str] | None:
    """The client names in ``clients.yaml``; None when it cannot be loaded.

    None means "unknown", and the caller then overlays every snapshot entry
    (fail-open), the pre-filter behaviour.
    """
    try:
        return set(load_clients())
    except (CwError, OSError, ValueError, yaml.YAMLError) as exc:
        _log.debug(
            "clients.yaml unreadable (%s); overlaying every tick snapshot",
            type(exc).__name__,
        )
        return None


def with_snapshot_ticks(events: list[OrchestratorEvent]) -> list[OrchestratorEvent]:
    """Return *events* plus one synthetic tick per client with a newer snapshot.

    A configured client whose snapshot is newer than its newest client-wide
    tick in *events* (or that has none there, e.g. pruned from the inbox) gets
    a ``dispatch.tick`` built from the snapshot, stamped at ``seen_at`` and
    appended. A client no longer in ``clients.yaml`` gets none; ticks already
    in *events* are never filtered. Nothing is persisted.
    """
    store = read_client_ticks()
    configured = _configured_client_names() if store.clients else None
    newest = _newest_client_wide_tick(events)
    synthetic = [
        OrchestratorEvent(
            type=OrchestratorEventType.DISPATCH_TICK,
            payload=dict(record.payload),
            created_at=record.seen_at,
        )
        for client, record in store.clients.items()
        if (configured is None or client in configured)
        and (client not in newest or record.seen_at > newest[client])
    ]
    return [*events, *synthetic]
