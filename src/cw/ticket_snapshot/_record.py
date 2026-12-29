"""Record a snapshot: store write, event, then the row's digest, in that order.

Order (RFC 0019 R13): the fetch happens before this module is called, with no
lock held. The store write takes no lock. Then, under ``dev_queue_lock`` (the
one bounded literal call, allowlisted in ``tests/test_config.py``), the queue
is loaded, the row is resolved, the event is recorded FIRST, and the two row
fields are set and saved. Rendering is left to the caller.

Observability: the event and the WARNING log take ``ticket_id`` and ``client``
from the validated snapshot, and ``comments`` is its length. No ticket text.

Author conflicts (RFC 0019 T2 R5, #3712): with ``detect_author_conflicts``
(the model-reported stdin path only; GitHub never flags) the step first reads
the row's previous snapshot, unlocked, and flags every comment whose id was
reported with a different non-null ``author_id``. A newly set flag records one
``ticket.snapshot_author_conflict`` event after the lock is released.

Late submissions (RFC 0028 H1, #4599): a document recorded after a newer snapshot
must not replace it. The ``only_if_newer``, ``compare_previous`` and
``expected_row_digest`` checks of :func:`record_snapshot` and
:func:`carry_conflicts` exist for that caller (``_pending``) and the CLI.

Claimed comments (RFC 0028 H2, #4598): a comment a session reported posting that
lacks the agent marker records one ``ticket.claimed_comment_unmarked`` event,
before the save, so the row's reported flag is stored with it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cw.dev_queue.crud import _find_ticket
from cw.dev_queue.storage import dev_queue_lock, load_dev_queue, save_dev_queue
from cw.events import record_event
from cw.exceptions import CwError
from cw.models import OrchestratorEventType
from cw.posted_comments import report_unmarked, ticket_rows
from cw.ticket_snapshot._fetch import snapshot_from_github
from cw.ticket_snapshot._models import (
    SnapshotComment,
    SnapshotRowMovedError,
    SnapshotUnreadableError,
    SnapshotUntrustedError,
    TicketSnapshot,
)
from cw.ticket_snapshot._store import read, write_snapshot

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import DevQueueStore, TicketTask

_log = logging.getLogger("cw.ticket_snapshot")

#: How often a record is recomputed for a row that changed meanwhile.
ROW_MOVED_ATTEMPTS = 3
_ROW_MOVED_MESSAGE = (
    "the queue row's snapshot kept changing while this one was compared with it"
)
_UNREADABLE_MESSAGE = "the queue row's snapshot could not be read for comparison"


@dataclass(frozen=True)
class SnapshotRecord:
    """What a recorded snapshot did. ``row_updated`` is False when no row matched.

    ``snapshot`` is the snapshot as stored: with ``detect_author_conflicts`` its
    comments carry the ``author_conflict`` flags this record computed, which the
    caller's in-memory input does not.
    """

    snapshot: TicketSnapshot
    ticket_id: str
    client: str
    snapshot_digest: str
    previous_digest: str | None
    refresh: bool
    comments: int
    row_updated: bool
    #: ``only_if_newer``: the row already carried one at least as new.
    superseded: bool = False
    #: ``expected_row_digest``: the row carried another digest.
    row_moved: bool = False


def current_row(ticket_id: str, client: str) -> TicketTask | None:
    """The queue row as it is now, read without the lock; None when absent.

    ``save_dev_queue`` writes atomically, so this sees the old or the new file,
    never a torn one. The same unlocked shape as ``cw.ticket_view``.
    """
    try:
        return _find_ticket(load_dev_queue(), ticket_id, client, warn=False)
    except CwError:
        return None
    except (OSError, ValueError) as exc:
        # Never-raise contract: a queue-store read can fail with OSError or a
        # JSON decode error (ValueError). Log the class only, never its text.
        _log.warning(
            "ticket snapshot current row unreadable; degrading to None"
            " ticket_id=%s client=%s error=%s",
            ticket_id,
            client,
            type(exc).__name__,
        )
        return None


@dataclass(frozen=True)
class PreviousSnapshot:
    """What the row carries before a record, and how much of it could be read.

    ``row_found`` is None when the queue itself could not be read. ``readable``
    is False then, and when the row's stored snapshot failed its read check;
    an absent row and a row with no digest are readable. ``digest`` is the row's
    value whether or not the file behind it could be read.
    """

    row_found: bool | None
    readable: bool
    digest: str | None = None
    snapshot: TicketSnapshot | None = None


def _row_or_none(
    store: DevQueueStore, ticket_id: str, client: str
) -> TicketTask | None:
    try:
        return _find_ticket(store, ticket_id, client, warn=False)
    except CwError:
        return None


def previous_snapshot_status(ticket_id: str, client: str) -> PreviousSnapshot:
    """Read the row and its stored snapshot, without the lock. Never raises."""
    try:
        row = _row_or_none(load_dev_queue(), ticket_id, client)
    except (OSError, ValueError, CwError) as exc:
        _log.warning(
            "ticket snapshot previous unreadable: queue ticket_id=%s client=%s"
            " error=%s",
            ticket_id,
            client,
            type(exc).__name__,
        )
        return PreviousSnapshot(row_found=None, readable=False)
    if row is None:
        return PreviousSnapshot(row_found=False, readable=True)
    try:
        snapshot = read(row)
    except (SnapshotUntrustedError, OSError) as exc:
        _log.warning(
            "ticket snapshot previous unreadable; author conflicts not compared"
            " ticket_id=%s client=%s reason=%s",
            ticket_id,
            client,
            exc.reason
            if isinstance(exc, SnapshotUntrustedError)
            else type(exc).__name__,
        )
        return PreviousSnapshot(
            row_found=True, readable=False, digest=row.snapshot_digest
        )
    return PreviousSnapshot(
        row_found=True, readable=True, digest=row.snapshot_digest, snapshot=snapshot
    )


def _author_ids(comments: list[SnapshotComment]) -> dict[str, set[str]]:
    ids: dict[str, set[str]] = {}
    for comment in comments:
        if comment.author_id is not None:
            ids.setdefault(comment.id, set()).add(comment.author_id.casefold())
    return ids


def flag_author_conflicts(
    snapshot: TicketSnapshot, previous: TicketSnapshot | None
) -> tuple[TicketSnapshot, int]:
    """Return *snapshot* with ``author_conflict`` set, and the newly set count.

    A comment id reported with two different non-null casefolded
    ``author_id`` values, in *previous* or within *snapshot*, is flagged. A
    flag in *previous* carries forward. ``None`` to a value is not a conflict.
    """
    earlier = previous.comments if previous is not None else []
    carried = {comment.id for comment in earlier if comment.author_conflict}
    seen = _author_ids(earlier)
    for comment_id, values in _author_ids(snapshot.comments).items():
        seen.setdefault(comment_id, set()).update(values)
    flagged: list[SnapshotComment] = []
    newly = 0
    for comment in snapshot.comments:
        conflict = len(seen.get(comment.id, ())) > 1
        if conflict and comment.id not in carried and not comment.author_conflict:
            newly += 1
        if conflict or comment.id in carried or comment.author_conflict:
            flagged.append(comment.model_copy(update={"author_conflict": True}))
        else:
            flagged.append(comment)
    return snapshot.model_copy(update={"comments": flagged}), newly


def _emit_author_conflict(snapshot: TicketSnapshot, digest: str, newly: int) -> None:
    """Record ``ticket.snapshot_author_conflict``; best-effort, never raises."""
    _log.warning(
        "ticket snapshot author conflict ticket_id=%s client=%s digest=%s comments=%d",
        snapshot.ticket_id,
        snapshot.client,
        digest,
        newly,
    )
    try:
        record_event(
            OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT,
            {
                "ticket_id": snapshot.ticket_id,
                "client": snapshot.client,
                "snapshot_digest": digest,
                "comments": newly,
            },
            correlation_id=snapshot.ticket_id,
        )
    except (CwError, OSError):
        _log.warning(
            "ticket.snapshot_author_conflict event not recorded ticket_id=%s",
            snapshot.ticket_id,
        )


def _is_superseded(task: TicketTask | None, snapshot: TicketSnapshot) -> bool:
    """Whether *task* already carries a snapshot at least as new as *snapshot*."""
    if task is None or task.snapshot_fetched_at is None:
        return False
    return task.snapshot_fetched_at >= snapshot.fetched_at


def _record_and_stamp(
    store: DevQueueStore,
    task: TicketTask | None,
    snapshot: TicketSnapshot,
    digest: str,
    *,
    refresh: bool,
) -> None:
    """Record the event, then stamp *task*. The caller holds ``dev_queue_lock``."""
    payload: dict[str, object] = {
        "ticket_id": snapshot.ticket_id,
        "client": snapshot.client,
        "snapshot_digest": digest,
        "previous_digest": task.snapshot_digest if task is not None else None,
        "refresh": refresh,
        "comments": len(snapshot.comments),
        "row_updated": task is not None,
    }
    record_event(
        OrchestratorEventType.TICKET_SNAPSHOT_RECORDED,
        payload,
        correlation_id=snapshot.ticket_id,
    )
    if task is None:
        return
    task.snapshot_digest = digest
    task.snapshot_fetched_at = snapshot.fetched_at
    report_unmarked(
        ticket_rows(store.tasks, snapshot.client, snapshot.ticket_id),
        snapshot.comments,
    )
    save_dev_queue(store)


def record_snapshot(
    snapshot: TicketSnapshot,
    *,
    refresh: bool = False,
    detect_author_conflicts: bool = False,
    only_if_newer: bool = False,
    compare_previous: bool = False,
    expected_row_digest: str | None = None,
) -> SnapshotRecord:
    """Write the store, record the event, and stamp the row when one matches.

    Three opt-in checks run under the lock. With *only_if_newer* a row already
    carrying a snapshot at least as new is left alone (``superseded``). With
    *expected_row_digest* a row carrying any other digest is left alone
    (``row_moved``). With *compare_previous* (and *detect_author_conflicts*,
    without which there are no flags to recompute) a row that changed since the
    flags were computed makes them be computed again, and
    :class:`SnapshotRowMovedError` is raised when it keeps changing.
    """
    compare = compare_previous and detect_author_conflicts
    for _ in range(ROW_MOVED_ATTEMPTS):
        flagged, newly = snapshot, 0
        compared: str | None = None
        if detect_author_conflicts:
            earlier = previous_snapshot_status(snapshot.ticket_id, snapshot.client)
            flagged, newly = flag_author_conflicts(snapshot, earlier.snapshot)
            compared = earlier.digest
        digest = write_snapshot(flagged)
        with dev_queue_lock(bounded=True):
            store = load_dev_queue()
            task = _row_or_none(store, snapshot.ticket_id, snapshot.client)
            previous = task.snapshot_digest if task is not None else None
            superseded = only_if_newer and _is_superseded(task, flagged)
            moved = expected_row_digest is not None and previous != expected_row_digest
            if compare and not superseded and previous != compared:
                continue
            stamped = not (superseded or moved)
            if stamped:
                _record_and_stamp(store, task, flagged, digest, refresh=refresh)
        if stamped:
            _log.warning(
                "ticket snapshot recorded ticket_id=%s client=%s digest=%s"
                " comments=%d row_updated=%s",
                snapshot.ticket_id,
                snapshot.client,
                digest,
                len(flagged.comments),
                task is not None,
            )
            if newly:
                _emit_author_conflict(flagged, digest, newly)
        return SnapshotRecord(
            snapshot=flagged,
            ticket_id=snapshot.ticket_id,
            client=snapshot.client,
            snapshot_digest=digest,
            previous_digest=previous,
            refresh=refresh,
            comments=len(flagged.comments),
            row_updated=stamped and task is not None,
            superseded=superseded,
            row_moved=moved,
        )
    raise SnapshotRowMovedError(_ROW_MOVED_MESSAGE)


def carry_conflicts(stale: TicketSnapshot) -> None:
    """Flag the row's current snapshot against *stale*, which it superseded.

    A document that arrives too late to be the row's snapshot still restrains:
    a comment id it reported with another author is flagged on the current one.
    The current snapshot keeps its ``fetched_at`` and is never overwritten by an
    older copy. An absent row, or a row with no snapshot, is nothing to carry.

    Raises :class:`SnapshotUnreadableError` when the row or its stored snapshot
    cannot be read, and :class:`SnapshotRowMovedError` when the row keeps
    changing: the caller keeps the document and tries again.
    """
    for _ in range(ROW_MOVED_ATTEMPTS):
        current = previous_snapshot_status(stale.ticket_id, stale.client)
        if not current.readable:
            raise SnapshotUnreadableError(_UNREADABLE_MESSAGE)
        if current.snapshot is None:
            return
        flagged, newly = flag_author_conflicts(current.snapshot, stale)
        if not newly:
            return
        record = record_snapshot(flagged, expected_row_digest=current.digest)
        if not record.row_moved:
            _emit_author_conflict(flagged, record.snapshot_digest, newly)
            return
    raise SnapshotRowMovedError(_ROW_MOVED_MESSAGE)


def record_snapshot_from_github(
    ticket_id: str,
    client: str,
    cwd: Path,
    *,
    refresh: bool = False,
) -> SnapshotRecord:
    """Fetch the GitHub issue live, then record it. Delegates; holds no lock itself."""
    snapshot = snapshot_from_github(ticket_id, client, cwd)
    return record_snapshot(snapshot, refresh=refresh)
