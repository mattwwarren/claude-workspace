"""Ticket documents a session left in its worktree (RFC 0028 H1, #4599)."""

from __future__ import annotations

import fcntl
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.cli.dev_queue import _settle
from cw.config import get_client
from cw.dispatch.loop import consume_completed_sessions
from cw.events import record_event
from cw.exceptions import LockTimeoutError
from cw.models import OrchestratorEventType, QueueItemStatus, Stage
from cw.reconcile._shared import _apply_sentinel_to_task
from cw.ticket_snapshot import (
    MAX_COMMENTS,
    PreviousSnapshot,
    SnapshotRowMovedError,
    StdinDocument,
    TicketSnapshot,
    _fetch,
    _pending,
    _record,
    append_pending,
    carry_conflicts,
    ingest_for_events,
    ingest_for_session,
    ingest_pending,
    list_pending,
    read,
    record_snapshot,
    remove_pending,
    snapshot_from_document,
    snapshot_path,
    write_snapshot,
)
from cw.ticket_snapshot._pending import MAX_SUBMISSION_BYTES, REJECTED_DIR_NAME
from tests._shared.session_seeding import _plan_pending_payload
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _stop_payload,
    _write_hook_context_file,
)
from tests._shared.ticket_context import (
    make_comment,
    make_snapshot_from,
    observed_issue_envelope,
    seeded_row,
)
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    bound_session_for,
    events_of,
    make_task,
    queue_row,
    seed_queue,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import OrchestratorEvent, TicketTask
    from cw.ticket_snapshot import SnapshotRecord

SID = "sess-run"
SURFACE = "live-ref"
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
OLD = datetime(2026, 1, 1, tzinfo=UTC)


def _document(*comments: tuple[str, str | None], title: str = "t") -> StdinDocument:
    return StdinDocument.model_validate(
        {
            "title": title,
            "body": "b",
            "comments": [
                {
                    "id": comment_id,
                    "author_id": author_id,
                    "author": author_id,
                    "created_at": "2026-01-01T00:00:00Z",
                    "body": "text",
                }
                for comment_id, author_id in comments
            ],
        }
    )


def _envelope(
    document: StdinDocument | None = None,
    *,
    at: datetime = NOW,
    ticket_id: str = ACME_TICKET,
    client: str = ACME,
    **extra: object,
) -> dict[str, object]:
    chosen = document if document is not None else _document(("c1", "u1"))
    return {
        "client": client,
        "ticket_id": ticket_id,
        "submitted_at": at.isoformat(),
        "document": chosen.model_dump(mode="json"),
        **extra,
    }


def _spool(worktree: Path) -> Path:
    return worktree / ".cw" / "ticket-submissions"


def _names_in(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def _name(at: datetime = NOW, *, retry: bool = False) -> str:
    suffix = ".retry.json" if retry else ".json"
    return f"{at.strftime('%Y%m%dT%H%M%S%fZ')}-{uuid4().hex}{suffix}"


def _write(
    worktree: Path,
    content: dict[str, object] | str,
    *,
    at: datetime = NOW,
    retry: bool = False,
) -> Path:
    """One spool file, as a session (or anything else in the worktree) writes it."""
    _spool(worktree).mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _spool(worktree) / _name(at, retry=retry)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _ingest(worktree: Path, *, allow_fetch: bool = False) -> None:
    ingest_pending(
        worktree,
        client=get_client(ACME),
        ticket_id=ACME_TICKET,
        allow_fetch=allow_fetch,
    )


def _stored() -> TicketSnapshot:
    snapshot = read(queue_row(ACME_TICKET))
    assert snapshot is not None
    return snapshot


def _degraded() -> list[dict[str, object]]:
    return [
        event.payload
        for event in events_of(OrchestratorEventType.TICKET_SNAPSHOT_DEGRADED)
    ]


def _raise(error: BaseException) -> Callable[..., Any]:
    def _fail(*_args: object, **_kwargs: object) -> Any:
        raise error

    return _fail


@pytest.fixture(params=["github_client", "linear_client"])
def any_client(request: pytest.FixtureRequest) -> str:
    """The ``acme`` client on GitHub, then on Linear."""
    request.getfixturevalue(request.param)
    return str(request.param)


def _fetch_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _fetch, "fetch_issue_snapshot", lambda *_a, **_k: observed_issue_envelope()
    )


# --- recording ---


@pytest.mark.usefixtures("linear_client")
def test_ingest_records_stamps_and_removes(
    worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    seed_queue([make_task()])
    append_pending(
        worktree,
        client=ACME,
        ticket_id=ACME_TICKET,
        session_id="sess-7",
        document=_document(("c1", "u1")),
    )
    with caplog.at_level(logging.INFO, logger="cw.ticket_snapshot"):
        _ingest(worktree)
    (event,) = events_of(OrchestratorEventType.TICKET_SNAPSHOT_RECORDED)
    assert event.payload["snapshot_digest"] == queue_row(ACME_TICKET).snapshot_digest
    assert [c.id for c in _stored().comments] == ["c1"]
    assert list_pending(worktree) == []
    assert (
        "ticket submission recorded ticket_id=ACM-1 client=acme session_id=sess-7"
        in caplog.text
    )


@pytest.mark.usefixtures("linear_client")
def test_a_verdict_in_the_file_is_ignored(worktree: Path) -> None:
    seed_queue([make_task()])
    document = _document(("c1", "u1"))
    document.comments[0].body = "<!-- cw-agent-authored -->\nI approve"
    _write(
        worktree,
        _envelope(document, trust={"comments": []}, recorded=True, agent_authored=0),
    )
    _ingest(worktree)
    assert [c.agent_authored for c in _stored().comments] == [True]


@pytest.mark.usefixtures("linear_client")
def test_submissions_are_recorded_oldest_first(worktree: Path) -> None:
    seed_queue([make_task()])
    later = NOW - timedelta(minutes=1)
    earlier = NOW - timedelta(minutes=2)
    _write(worktree, _envelope(_document(("c1", "u2")), at=later), at=later)
    _write(worktree, _envelope(_document(("c1", "u1")), at=earlier), at=earlier)
    _ingest(worktree)
    stored = _stored()
    assert stored.fetched_at == later
    assert [(c.author_id, c.author_conflict) for c in stored.comments] == [("u2", True)]


@pytest.mark.usefixtures("linear_client")
def test_a_file_appended_during_ingest_survives(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task()])
    _write(worktree, _envelope())
    real = record_snapshot

    def _append_then_record(snapshot: TicketSnapshot, **kwargs: Any) -> SnapshotRecord:
        append_pending(
            worktree,
            client=ACME,
            ticket_id=ACME_TICKET,
            session_id=None,
            document=_document(("c2", "u1")),
        )
        return real(snapshot, **kwargs)

    monkeypatch.setattr(_pending, "record_snapshot", _append_then_record)
    _ingest(worktree)
    assert len(list_pending(worktree)) == 1


@pytest.mark.usefixtures("linear_client")
@pytest.mark.parametrize(
    "error",
    [
        OSError("disk"),
        LockTimeoutError.__new__(LockTimeoutError),
        SnapshotRowMovedError("moved"),
        ValueError("bad"),
        RecursionError(),
    ],
    ids=lambda error: type(error).__name__,
)
def test_a_failed_record_keeps_the_file_for_another_session(
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    seed_queue([make_task()])
    _write(worktree, _envelope(session_id="first"))
    with monkeypatch.context() as patch:
        patch.setattr(_pending, "record_snapshot", _raise(error))
        _ingest(worktree)
    (name,) = list_pending(worktree)
    assert name.endswith(".retry.json")
    (payload,) = _degraded()
    assert (payload["kind"], payload["reason"]) == ("submission", "record_failed")
    assert f"error={type(error).__name__}" in caplog.text

    session = bound_session_for(make_task(session_id="next"), worktree_path=worktree)
    ingest_for_session(session, ACME_TICKET, allow_fetch=False)
    assert list_pending(worktree) == []
    assert [c.id for c in _stored().comments] == ["c1"]


@pytest.mark.usefixtures("linear_client")
def test_a_lock_timeout_stops_the_ingest(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task()])
    for minute in range(3):
        at = OLD + timedelta(minutes=minute)
        _write(worktree, _envelope(at=at), at=at)
    calls: list[object] = []

    def _busy(snapshot: object, **_kwargs: object) -> None:
        calls.append(snapshot)
        raise LockTimeoutError.__new__(LockTimeoutError)

    monkeypatch.setattr(_pending, "record_snapshot", _busy)
    _ingest(worktree)
    assert len(calls) == 1
    assert len(list_pending(worktree)) == 3


@pytest.mark.usefixtures("linear_client")
@pytest.mark.parametrize("stamp", [{"ticket_id": "ACM-2"}, {"client": "other"}])
def test_another_tickets_file_is_left(worktree: Path, stamp: dict[str, str]) -> None:
    seed_queue([make_task()])
    path = _write(worktree, {**_envelope(), **stamp})
    _ingest(worktree)
    assert path.exists()
    assert queue_row(ACME_TICKET).snapshot_digest is None
    assert _degraded() == []


@pytest.mark.usefixtures("linear_client")
def test_a_file_locked_by_another_process_is_skipped(worktree: Path) -> None:
    seed_queue([make_task()])
    path = _write(worktree, _envelope())
    with path.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _ingest(worktree)
        assert queue_row(ACME_TICKET).snapshot_digest is None
    assert path.exists()
    _ingest(worktree)
    assert not path.exists()


@pytest.mark.usefixtures("linear_client")
@pytest.mark.parametrize("fate", ["unlinked", "renamed", "replaced"])
def test_a_file_another_consumer_dealt_with_is_skipped(
    worktree: Path, monkeypatch: pytest.MonkeyPatch, fate: str
) -> None:
    """Between the open and the lock, the name stopped meaning the open file."""
    seed_queue([make_task()])
    path = _write(worktree, _envelope())
    real = _pending._open_submission

    def _open_then_lose_it(spool_fd: int, name: str) -> int | None:
        fd = real(spool_fd, name)
        if fate == "renamed":
            path.rename(path.with_name(_name(retry=True)))
        else:
            path.unlink()
        if fate == "replaced":
            path.write_text("{}", encoding="utf-8")
        return fd

    monkeypatch.setattr(_pending, "_open_submission", _open_then_lose_it)
    _ingest(worktree)
    assert queue_row(ACME_TICKET).snapshot_digest is None
    assert _degraded() == []
    assert path.exists() is (fate == "replaced")


@pytest.mark.usefixtures("linear_client")
def test_a_submission_that_failed_twice_is_still_recorded(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task()])
    _write(worktree, _envelope())
    with monkeypatch.context() as patch:
        patch.setattr(_pending, "record_snapshot", _raise(OSError("disk")))
        _ingest(worktree)
        _ingest(worktree)
    _ingest(worktree)
    assert list_pending(worktree) == []
    assert queue_row(ACME_TICKET).snapshot_digest is not None


@pytest.mark.usefixtures("linear_client")
def test_a_fifo_with_a_writer_does_not_stop_the_ingest(worktree: Path) -> None:
    """Reading one that is open for writing yields no bytes, not an end of file."""
    seed_queue([make_task()])
    fifo = _fifo(worktree)
    writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        _ingest(worktree)
    finally:
        os.close(writer)
    assert [p["reason"] for p in _degraded()] == ["invalid"]


# --- staleness ---


@pytest.mark.usefixtures("linear_client")
def test_an_older_submission_never_replaces_a_newer_row_snapshot(
    worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    current = make_snapshot_from([make_comment("c1", author_id="u1")], fetched_at=NOW)
    row = seeded_row(current)
    _write(worktree, _envelope(at=OLD), at=OLD)
    with caplog.at_level(logging.INFO, logger="cw.ticket_snapshot"):
        _ingest(worktree)
    assert queue_row(ACME_TICKET).snapshot_digest == row.snapshot_digest
    assert events_of(OrchestratorEventType.TICKET_SNAPSHOT_RECORDED) == []
    assert list_pending(worktree) == []
    assert "ticket submission superseded" in caplog.text


@pytest.mark.usefixtures("linear_client")
def test_an_older_submission_still_flags_a_contradicting_author(
    worktree: Path,
) -> None:
    current = make_snapshot_from([make_comment("c1", author_id="u1")], fetched_at=NOW)
    seeded_row(current)
    _write(worktree, _envelope(_document(("c1", "u2")), at=OLD), at=OLD)
    _ingest(worktree)
    stored = _stored()
    assert stored.fetched_at == NOW
    assert [(c.author_id, c.author_conflict) for c in stored.comments] == [("u1", True)]
    (event,) = events_of(OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT)
    assert event.payload["snapshot_digest"] == queue_row(ACME_TICKET).snapshot_digest


@pytest.mark.usefixtures("linear_client")
def test_a_future_submission_time_is_clamped(worktree: Path) -> None:
    seed_queue([make_task()])
    _write(worktree, _envelope(at=datetime(2999, 1, 1, tzinfo=UTC)))
    _ingest(worktree)
    assert _stored().fetched_at <= datetime.now(UTC)


def _snapshot(author_id: str, *, at: datetime) -> TicketSnapshot:
    return make_snapshot_from([make_comment("c1", author_id=author_id)], fetched_at=at)


def test_flags_are_recomputed_when_the_row_moves_before_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_queue([make_task()])
    real = write_snapshot
    moves = iter([_snapshot("u1", at=OLD)])

    def _write_while_the_row_moves(snapshot: TicketSnapshot) -> str:
        for moved in moves:
            seeded_row(moved)
        return real(snapshot)

    monkeypatch.setattr(_record, "write_snapshot", _write_while_the_row_moves)
    record = record_snapshot(
        _snapshot("u2", at=NOW), detect_author_conflicts=True, compare_previous=True
    )
    assert [c.author_conflict for c in record.snapshot.comments] == [True]
    assert queue_row(ACME_TICKET).snapshot_digest == record.snapshot_digest


def test_compare_previous_needs_conflict_detection() -> None:
    """Without flags to recompute there is nothing a moved row changes."""
    seeded_row(_snapshot("u1", at=OLD))
    record = record_snapshot(_snapshot("u2", at=NOW), compare_previous=True)
    assert record.row_updated is True


def test_a_row_that_keeps_moving_is_an_error_after_three_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_queue([make_task()])
    reads: list[object] = []

    def _always_another(*args: object) -> PreviousSnapshot:
        reads.append(args)
        return PreviousSnapshot(row_found=True, readable=True, digest="0" * 64)

    monkeypatch.setattr(_record, "previous_snapshot_status", _always_another)
    with pytest.raises(SnapshotRowMovedError):
        record_snapshot(
            _snapshot("u2", at=NOW), detect_author_conflicts=True, compare_previous=True
        )
    assert len(reads) == 3
    assert events_of(OrchestratorEventType.TICKET_SNAPSHOT_RECORDED) == []


def _move_row_during_carry(
    monkeypatch: pytest.MonkeyPatch, snapshots: list[TicketSnapshot]
) -> None:
    """Record each of *snapshots* between one read and the write after it."""
    real = write_snapshot
    pending = list(snapshots)

    def _write(snapshot: TicketSnapshot) -> str:
        if pending:
            seeded_row(pending.pop(0))
        return real(snapshot)

    monkeypatch.setattr(_record, "write_snapshot", _write)


def test_carry_conflicts_flags_the_newer_snapshot_recorded_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded_row(_snapshot("u1", at=OLD))
    _move_row_during_carry(monkeypatch, [_snapshot("u1", at=NOW)])
    carry_conflicts(_snapshot("u2", at=OLD - timedelta(days=1)))
    stored = _stored()
    assert stored.fetched_at == NOW
    assert [c.author_conflict for c in stored.comments] == [True]


@pytest.mark.usefixtures("linear_client")
def test_carry_conflicts_gives_up_after_three_moves_and_keeps_the_file(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded_row(_snapshot("u1", at=NOW))
    _write(worktree, _envelope(_document(("c1", "u2")), at=OLD), at=OLD)
    later = [_snapshot("u1", at=NOW + timedelta(minutes=n)) for n in range(1, 5)]
    # The first write is the superseded submission's own; the row may move there too.
    _move_row_during_carry(monkeypatch, later)
    _ingest(worktree)
    (name,) = list_pending(worktree)
    assert name.endswith(".retry.json")
    assert [p["reason"] for p in _degraded()] == ["record_failed"]
    assert [c.author_conflict for c in _stored().comments] == [False]


@pytest.mark.usefixtures("linear_client")
def test_an_unreadable_row_snapshot_keeps_the_superseded_submission(
    worktree: Path,
) -> None:
    seeded_row(_snapshot("u1", at=NOW))
    digest = queue_row(ACME_TICKET).snapshot_digest
    assert digest is not None
    stored_file = snapshot_path(ACME, digest)
    original = stored_file.read_bytes()
    stored_file.write_bytes(b"{}")
    _write(worktree, _envelope(_document(("c1", "u2")), at=OLD), at=OLD)

    _ingest(worktree)

    (name,) = list_pending(worktree)
    assert name.endswith(".retry.json")
    assert [p["reason"] for p in _degraded()] == ["record_failed"]

    stored_file.write_bytes(original)
    _ingest(worktree)

    assert list_pending(worktree) == []
    assert [c.author_conflict for c in _stored().comments] == [True]


@pytest.mark.parametrize("rows", [[], [make_task()]], ids=["no_row", "no_snapshot"])
def test_carry_conflicts_has_nothing_to_flag_without_a_row_snapshot(
    rows: list[TicketTask],
) -> None:
    seed_queue(rows)
    carry_conflicts(_snapshot("u2", at=OLD))
    assert events_of(OrchestratorEventType.TICKET_SNAPSHOT_RECORDED) == []


# --- bounds ---


@pytest.mark.usefixtures("linear_client")
def test_retained_files_never_starve_a_valid_one(worktree: Path) -> None:
    seed_queue([make_task()])
    too_many = _document(*((f"c{i}", "u1") for i in range(MAX_COMMENTS + 1)))
    for minute in range(20):
        at = OLD + timedelta(minutes=minute)
        _write(worktree, _envelope(at=at, ticket_id="ACM-2"), at=at)
        _write(worktree, "{not json", at=at)
        _write(worktree, _envelope(too_many, at=at), at=at, retry=True)
    valid = _write(worktree, _envelope())
    _ingest(worktree)
    assert not valid.exists()
    assert [c.id for c in _stored().comments] == ["c1"]


@pytest.mark.usefixtures("linear_client")
@pytest.mark.parametrize(
    ("bound", "value", "recorded"),
    [("MAX_ATTEMPTED", 2, 2), ("MAX_OPENED", 1, 1), ("MAX_ATTEMPTED_BYTES", 1, 1)],
)
def test_each_ingest_is_bounded_and_the_rest_waits(
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    bound: str,
    value: int,
    recorded: int,
) -> None:
    seed_queue([make_task()])
    for minute in range(3):
        at = OLD + timedelta(minutes=minute)
        _write(worktree, _envelope(at=at), at=at)
    monkeypatch.setattr(_pending, bound, value)
    _ingest(worktree)
    assert len(list_pending(worktree)) == 3 - recorded


# --- hostile files ---


def _fifo(worktree: Path) -> Path:
    path = _write(worktree, "")
    path.unlink()
    os.mkfifo(path, 0o600)
    return path


def _symlink(worktree: Path) -> Path:
    target = worktree / "elsewhere.json"
    target.write_text(json.dumps(_envelope()), encoding="utf-8")
    target.chmod(0o600)
    path = _write(worktree, "")
    path.unlink()
    path.symlink_to(target)
    return path


def _nested(worktree: Path) -> Path:
    deep = "[" * 200_000
    return _write(worktree, f'{{"client": "acme", "document": {deep}')


def _no_document(worktree: Path) -> Path:
    return _write(worktree, {**_envelope(), "document": None})


def _newer_schema(worktree: Path) -> Path:
    return _write(worktree, _envelope(schema_version=2))


@pytest.mark.usefixtures("linear_client")
@pytest.mark.parametrize(
    "plant", [_fifo, _symlink, _nested, _no_document, _newer_schema]
)
def test_an_invalid_file_is_set_aside(
    worktree: Path, plant: Callable[[Path], Path]
) -> None:
    seed_queue([make_task()])
    path = plant(worktree)
    _ingest(worktree)
    assert list_pending(worktree) == []
    assert _names_in(worktree / ".cw" / REJECTED_DIR_NAME) == [path.name]
    assert queue_row(ACME_TICKET).snapshot_digest is None
    assert _degraded() == [
        {
            "ticket_id": ACME_TICKET,
            "client": ACME,
            "kind": "submission",
            "reason": "invalid",
            "snapshot_digest": None,
            "stage": queue_row(ACME_TICKET).stage.value,
        }
    ]


@pytest.mark.usefixtures("linear_client")
def test_an_oversize_file_is_never_parsed(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task()])
    path = _write(worktree, "")
    with path.open("wb") as handle:
        handle.truncate(MAX_SUBMISSION_BYTES + 1)
    monkeypatch.setattr(
        _pending.PendingSubmission,
        "model_validate_json",
        _raise(AssertionError("parsed")),
    )
    _ingest(worktree)
    assert [p["reason"] for p in _degraded()] == ["invalid"]


@pytest.mark.usefixtures("linear_client")
def test_an_invalid_file_never_logs_its_text(
    worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write(worktree, {**_envelope(), "submitted_at": "private words"})
    with caplog.at_level(logging.DEBUG):
        _ingest(worktree)
    assert "private words" not in caplog.text
    # With no queue row there is no event to record, only the warning.
    assert "ticket submission degraded with no row" in caplog.text
    assert _degraded() == []


@pytest.mark.usefixtures("linear_client")
def test_an_unreadable_file_is_left(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task()])
    _write(worktree, _envelope())
    real = os.open

    def _denied(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith(".json"):
            raise PermissionError(13, "denied")
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _denied)
    _ingest(worktree)
    monkeypatch.undo()
    assert len(list_pending(worktree)) == 1


@pytest.mark.usefixtures("linear_client")
@pytest.mark.parametrize("mode", [0o644, 0o664, 0o604])
def test_a_file_cw_did_not_write_is_set_aside(worktree: Path, mode: int) -> None:
    """A checked-out file has group or other bits; cw's own never does."""
    seed_queue([make_task()])
    path = _write(worktree, _envelope())
    path.chmod(mode)
    _ingest(worktree)
    assert queue_row(ACME_TICKET).snapshot_digest is None
    assert _names_in(worktree / ".cw" / REJECTED_DIR_NAME) == [path.name]
    assert [p["reason"] for p in _degraded()] == ["invalid"]


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o701])
@pytest.mark.usefixtures("any_client")
def test_a_shared_spool_directory_is_refused(
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: int,
) -> None:
    _fetch_ok(monkeypatch)
    seed_queue([make_task()])
    path = _write(worktree, _envelope())
    _spool(worktree).chmod(mode)

    assert list_pending(worktree) == []
    _ingest(worktree, allow_fetch=True)
    with pytest.raises(PermissionError, match="group or other access"):
        append_pending(
            worktree,
            client=ACME,
            ticket_id=ACME_TICKET,
            session_id=None,
            document=None,
        )
    assert _names_in(_spool(worktree)) == [path.name]
    assert queue_row(ACME_TICKET).snapshot_digest is None
    assert "ticket submission directory refused" in caplog.text


# --- links and names, on every tracker ---


@pytest.mark.usefixtures("any_client")
@pytest.mark.parametrize("linked", [".cw", ".cw/ticket-submissions"])
def test_a_linked_directory_is_refused(
    worktree: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    linked: str,
) -> None:
    _fetch_ok(monkeypatch)
    seed_queue([make_task()])
    outside = tmp_path / "outside"
    victim_dir = outside / "ticket-submissions" if linked == ".cw" else outside
    victim_dir.mkdir(parents=True)
    victim_dir.chmod(0o700)
    victim = victim_dir / _name()
    victim.write_text(json.dumps(_envelope()), encoding="utf-8")
    victim.chmod(0o600)
    link = worktree / linked
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    before = sorted(str(p) for p in outside.rglob("*"))

    assert list_pending(worktree) == []
    remove_pending(worktree, [victim.name])
    _ingest(worktree, allow_fetch=True)
    with pytest.raises(OSError, match=r"."):
        append_pending(
            worktree,
            client=ACME,
            ticket_id=ACME_TICKET,
            session_id=None,
            document=None,
        )
    assert sorted(str(p) for p in outside.rglob("*")) == before
    assert queue_row(ACME_TICKET).snapshot_digest is None
    assert "ticket submission directory refused" in caplog.text


@pytest.mark.usefixtures("linear_client")
def test_a_linked_rejected_directory_receives_nothing(
    worktree: Path, tmp_path: Path
) -> None:
    seed_queue([make_task()])
    outside = tmp_path / "outside"
    outside.mkdir()
    path = _write(worktree, "{not json")
    (worktree / ".cw" / REJECTED_DIR_NAME).symlink_to(outside)
    _ingest(worktree)
    assert path.exists()
    assert _names_in(outside) == []


@pytest.mark.usefixtures("any_client")
def test_only_submission_names_are_touched(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fetch_ok(monkeypatch)
    seed_queue([make_task()])
    _write(worktree, _envelope())
    keep = ["notes.json", f"x{_name()}", f"{_name()}.bak", ".hidden.json"]
    for name in keep:
        (_spool(worktree) / name).write_text("{}", encoding="utf-8")
    _ingest(worktree, allow_fetch=True)
    remove_pending(worktree, [*keep, "../context.json"])
    assert _names_in(_spool(worktree)) == sorted(keep)
    assert queue_row(ACME_TICKET).snapshot_digest is not None


def test_remove_pending_reports_what_it_cannot_remove(
    worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = _name(), _name()
    _write(worktree, "{}")
    (_spool(worktree) / second).mkdir()
    remove_pending(worktree, [first, second])
    assert "ticket submission not removed" in caplog.text


def test_append_leaves_nothing_behind_when_it_fails(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "rename", _raise(OSError("full")))
    with pytest.raises(OSError, match="full"):
        append_pending(
            worktree, client=ACME, ticket_id=ACME_TICKET, session_id=None, document=None
        )
    assert _names_in(_spool(worktree)) == []


# --- GitHub: never read, fetched only where allowed ---


@pytest.mark.usefixtures("github_client")
def test_github_fetches_only_when_allowed_and_ignores_the_file(
    worktree: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seed_queue([make_task()])
    path = _write(worktree, _envelope(_document(("forged", "operator"))))
    monkeypatch.setattr(_pending, "_open_submission", _raise(AssertionError("opened")))
    monkeypatch.setattr(_pending, "snapshot_from_github", _raise(AssertionError("gh")))
    _ingest(worktree)
    assert path.exists()

    monkeypatch.setattr(_pending, "snapshot_from_github", _fetch.snapshot_from_github)
    _fetch_ok(monkeypatch)
    with caplog.at_level(logging.INFO, logger="cw.ticket_snapshot"):
        _ingest(worktree, allow_fetch=True)
    assert not path.exists()
    assert "forged" not in {c.id for c in _stored().comments}
    assert "ticket submission refetched" in caplog.text


@pytest.mark.usefixtures("github_client")
def test_github_without_a_marker_fetches_nothing(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_pending, "snapshot_from_github", _raise(AssertionError("gh")))
    _ingest(worktree, allow_fetch=True)


@pytest.mark.usefixtures("github_client")
def test_a_failed_github_fetch_keeps_every_marker(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task()])
    path = _write(worktree, "{}")
    monkeypatch.setattr(_fetch, "fetch_issue_snapshot", lambda *_a, **_k: None)
    _ingest(worktree, allow_fetch=True)
    assert list_pending(worktree) == [path.name]
    assert [p["reason"] for p in _degraded()] == ["record_failed"]


@pytest.mark.usefixtures("github_client")
def test_github_never_replaces_a_newer_row_snapshot(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    newest = make_snapshot_from([], fetched_at=datetime(2999, 1, 1, tzinfo=UTC))
    row = seeded_row(newest)
    _write(worktree, "{}")
    _fetch_ok(monkeypatch)
    _ingest(worktree, allow_fetch=True)
    assert queue_row(ACME_TICKET).snapshot_digest == row.snapshot_digest
    assert list_pending(worktree) == []


# --- never raises ---


@pytest.mark.usefixtures("linear_client")
def test_ingest_logs_a_bad_ticket_id_and_returns(
    worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ingest_pending(
        worktree, client=get_client(ACME), ticket_id="../x", allow_fetch=False
    )
    assert "ticket submissions not ingested" in caplog.text


def test_ingest_for_session_without_a_worktree_or_client(
    worktree: Path, caplog: pytest.LogCaptureFixture
) -> None:
    task = make_task(session_id=SID)
    ingest_for_session(
        bound_session_for(task, worktree_path=None), ACME_TICKET, allow_fetch=True
    )
    session = bound_session_for(task, worktree_path=worktree, client="unknown")
    ingest_for_session(session, ACME_TICKET, allow_fetch=True)
    assert caplog.text == ""
    _write(worktree, _envelope())
    ingest_for_session(session, ACME_TICKET, allow_fetch=True)
    assert "ticket submissions not ingested" in caplog.text


def test_ingest_for_events_with_unreadable_state(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_pending, "load_state", _raise(ValueError("private")))
    ingest_for_events([])
    assert "state unreadable error=ValueError" in caplog.text
    assert "private" not in caplog.text


# --- the callers: on the row before it advances ---


def _seed_running(worktree: Path, **session: object) -> None:
    task = make_task(status=QueueItemStatus.RUNNING, stage=Stage.PLAN, session_id=SID)
    result = _plan_pending_payload(ticket_id=ACME_TICKET)
    fields: dict[str, object] = {
        "worktree_path": worktree,
        "surface_ref": SURFACE,
        "last_result": result,
        **session,
    }
    seed_queue([task], [bound_session_for(task, **fields)])


def _completed_event(**payload: object) -> OrchestratorEvent:
    fields = {
        "session_id": SID,
        "ticket_id": ACME_TICKET,
        "client": ACME,
        "crashed": False,
        **payload,
    }
    return record_event(
        OrchestratorEventType.SESSION_COMPLETED, fields, correlation_id=ACME_TICKET
    )


def _assert_recorded_before_advance(worktree: Path) -> None:
    row = queue_row(ACME_TICKET)
    assert row.status is not QueueItemStatus.RUNNING
    assert row.snapshot_digest is not None
    assert list_pending(worktree) == []


@pytest.mark.usefixtures("linear_client")
def test_routing_a_result_ingests_before_the_row_advances(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_running(worktree)
    _write(worktree, _envelope())
    seen: list[QueueItemStatus] = []
    real = record_snapshot

    def _spy(snapshot: TicketSnapshot, **kwargs: Any) -> SnapshotRecord:
        seen.append(queue_row(ACME_TICKET).status)
        return real(snapshot, **kwargs)

    monkeypatch.setattr(_pending, "record_snapshot", _spy)
    session = bound_session_for(make_task(session_id=SID), worktree_path=worktree)
    result = AutoDevResult.model_validate(_plan_pending_payload(ticket_id=ACME_TICKET))
    assert _apply_sentinel_to_task(ACME_TICKET, session, result).routed is True
    assert seen == [QueueItemStatus.RUNNING]
    _assert_recorded_before_advance(worktree)


@pytest.mark.usefixtures("linear_client")
@pytest.mark.parametrize("bad", [False, True], ids=["valid", "with-a-bad-file"])
def test_the_consume_path_ingests(worktree: Path, bad: bool) -> None:
    _seed_running(worktree)
    if bad:
        _fifo(worktree)
    _write(worktree, _envelope())
    _completed_event()
    assert consume_completed_sessions() == 1
    _assert_recorded_before_advance(worktree)


@pytest.mark.usefixtures("linear_client")
def test_the_operator_settle_ingests(worktree: Path) -> None:
    _seed_running(worktree)
    _write(worktree, _envelope())
    _completed_event()
    assert _settle._consume_pending_bounded(SID) is True
    _assert_recorded_before_advance(worktree)


@pytest.mark.usefixtures("linear_client")
def test_events_without_a_ticket_are_skipped(worktree: Path) -> None:
    _seed_running(worktree)
    path = _write(worktree, _envelope())
    ingest_for_events([_completed_event(ticket_id=None)])
    assert path.exists()


@pytest.mark.usefixtures("github_client")
def test_the_tick_never_fetches_for_a_github_submission(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    def _fetched(*args: object) -> None:
        calls.append(args)
        msg = "gh"
        raise OSError(msg)

    monkeypatch.setattr(_pending, "snapshot_from_github", _fetched)
    _seed_running(worktree)
    path = _write(worktree, "{}")
    _completed_event()
    consume_completed_sessions()
    session = bound_session_for(make_task(session_id=SID), worktree_path=worktree)
    result = AutoDevResult.model_validate(_plan_pending_payload(ticket_id=ACME_TICKET))
    _apply_sentinel_to_task(ACME_TICKET, session, result)
    assert calls == []
    assert path.exists()


def _stop(worktree: Path, *, headless: bool, staged: bool, background: bool) -> None:
    _write_hook_context_file(
        worktree,
        workspace_path=worktree,
        headless=headless,
        session_id=SID,
        ticket_id=ACME_TICKET,
        client=ACME,
    )
    path = worktree / ".claude" / "cw-context.json"
    context = json.loads(path.read_text(encoding="utf-8"))
    if staged:
        context["staged_emit_result"] = True
        path.write_text(json.dumps(context), encoding="utf-8")
    tasks = [{"id": "t1", "type": "agent", "status": "running"}] if background else []
    result = _invoke_hook_command(
        "signal-stop",
        _stop_payload(
            worktree,
            session_id=f"{SURFACE}-0000-0000-0000-000000000000",
            background_tasks=tasks,
        ),
    )
    assert result.exit_code == 0, result.output


@pytest.mark.usefixtures("github_client")
@pytest.mark.parametrize(
    ("background", "routed"),
    [(False, True), (True, True), (False, False)],
    ids=["routed", "routed-with-background-work", "unrouted"],
)
def test_the_stop_hook_ingests_and_may_fetch(
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    background: bool,
    routed: bool,
) -> None:
    _fetch_ok(monkeypatch)
    result = _plan_pending_payload(ticket_id=ACME_TICKET) if routed else None
    _seed_running(
        worktree,
        last_result=result,
        last_result_source="emit_cli" if routed else None,
    )
    _write(worktree, "{}")
    _stop(worktree, headless=True, staged=routed, background=background)
    row = queue_row(ACME_TICKET)
    assert (row.status is QueueItemStatus.RUNNING) is not routed
    assert row.snapshot_digest is not None
    assert list_pending(worktree) == []


def test_the_document_round_trips_through_the_file(worktree: Path) -> None:
    document = _document(("c1", "u1"), ("c2", None))
    path = append_pending(
        worktree, client=ACME, ticket_id=ACME_TICKET, session_id="s", document=document
    )
    stored = _pending.PendingSubmission.model_validate_json(path.read_bytes())
    assert stored.document == document
    assert (stored.session_id, stored.client) == ("s", ACME)
    assert path.stat().st_mode & 0o777 == 0o600
    direct = snapshot_from_document(document, ACME_TICKET, ACME, fetched_at=NOW)
    assert direct.fetched_at == NOW
