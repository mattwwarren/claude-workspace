"""Retention sweep for the dated event-inbox archives (#4026).

The inbox auto-prune (#1980) moves the events it trims into
``events/inbox.<UTC date>.jsonl``. The only code that reads those files back is
:func:`read_event_history` (``cw usage-report --flow``, #4244), which never
changes them. Nothing removed them, so they grew without bound. This module
deletes archives whose filename date is more than
``event_archive_retention_days`` before today (UTC); ``0`` keeps them forever.

Only names matching :data:`ARCHIVE_NAME_RE` with a valid date, that are regular
files and not symlinks, are ever touched. The live ``inbox.jsonl``, its lock,
the cursors and the session-store archives (``sessions.*.json`` in the state
dir, read by ``find_session_by_id``) are never matched.

No lock is taken: the archive writer in :mod:`cw.events` only ever appends to
today's file, and the cutoff is at least one day before today, so the sweep and
the writer can never touch the same file. The writer's name format is pinned by
a drift test against ``cw.events._archive_path_for_today`` rather than imported.

The caller is the dispatch loop's post-tick steps
(``cw.dispatch.loop._run_post_tick_steps_guarded``), which hold no guarded
lock. :func:`auto_sweep_event_archives` is self-guarding: it gates itself on
:data:`SWEEP_INTERVAL`, records each due run in the ``event_archive_retention.json``
sidecar (the cadence gate and the record ``cw doctor``'s ``event-archives``
check reads), and catches its own ``OSError``/``ValueError``. It emits no event.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Literal, NamedTuple

from pydantic import BaseModel

from cw.config import events_dir
from cw.events import _parse_lines, read_events
from cw.models import OrchestratorEventType
from cw.sidecar_status import is_due, read_sidecar, write_sidecar

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cw.models import OrchestratorConfig, OrchestratorEvent

_log = logging.getLogger("cw.event_archive_retention")

_STATUS_FILENAME = "event_archive_retention.json"

# The archive filename ``cw.events._archive_path_for_today`` writes.
ARCHIVE_NAME_RE = re.compile(r"^inbox\.(\d{4}-\d{2}-\d{2})\.jsonl$")
# How often the dispatch loop sweeps. A fixed constant, like the diagnostics
# sweep's 1 h throttle: archives are dated by day, so a finer cadence buys
# nothing and a config key would be a knob no one asked for.
SWEEP_INTERVAL = timedelta(hours=1)


class ArchiveSweepStatus(BaseModel):
    """The sidecar record of the most recent event-archive sweep."""

    last_run_at: datetime
    status: Literal["ok", "failed"]
    removed_files: int = 0
    freed_bytes: int = 0
    errors: int = 0
    retention_days: int
    error: str | None = None


@dataclass
class SweepResult:
    """What one sweep did; ``errors`` counts archives that could not be removed."""

    removed_files: int = 0
    freed_bytes: int = 0
    errors: int = 0


class ArchiveUsage(NamedTuple):
    """Archive count, total bytes and oldest filename date (None when empty)."""

    files: int
    bytes: int
    oldest: date | None


class _Archive(NamedTuple):
    path: Path
    day: date


def read_sweep_status() -> ArchiveSweepStatus | None:
    """Return the last sweep's record, or None when absent or unreadable."""
    return read_sidecar(_STATUS_FILENAME, ArchiveSweepStatus)


def _archive_day(name: str) -> date | None:
    """Return the date in an archive filename, or None for any other name."""
    match = ARCHIVE_NAME_RE.match(name)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _archives(root: Path) -> Iterator[_Archive]:
    """Yield every dated archive name under *root*; nothing when it is missing.

    Any other ``OSError`` listing *root* propagates, so the caller records it.
    """
    try:
        entries = sorted(root.iterdir())
    except FileNotFoundError:
        return
    for path in entries:
        day = _archive_day(path.name)
        if day is not None:
            yield _Archive(path, day)


def _lstat(path: Path) -> os.stat_result:
    """``os.lstat``, as a module seam tests can replace without patching ``os``."""
    return os.lstat(path)


def _regular_file_size(path: Path) -> int | None:
    """Return *path*'s size if it is a regular file (not a symlink), else None.

    ``FileNotFoundError`` (removed since listing) is also None; any other
    ``OSError`` propagates.
    """
    try:
        st = _lstat(path)
    except FileNotFoundError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def _remove(archive: _Archive, result: SweepResult) -> None:
    """Delete one expired archive, counting a failure instead of raising."""
    try:
        size = _regular_file_size(archive.path)
        if size is None:
            return
        archive.path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        result.errors += 1
        _log.warning(
            "could not remove event archive %s: %s",
            archive.path.name,
            type(exc).__name__,
        )
        return
    result.removed_files += 1
    result.freed_bytes += size


def sweep_event_archives(retention_days: int, now: datetime) -> SweepResult:
    """Delete archives dated before ``(now - retention_days)``; 0 deletes nothing.

    A naive *now* is taken as UTC. Per-file failures are counted in
    ``errors`` and the sweep continues; an ``OSError`` listing the events dir
    itself propagates.
    """
    result = SweepResult()
    if retention_days <= 0:
        return result
    now_utc = now.replace(tzinfo=UTC) if now.tzinfo is None else now
    try:
        cutoff = (now_utc.astimezone(UTC) - timedelta(days=retention_days)).date()
    except OverflowError:
        # Why: an overflowing cutoff means "older than any representable date",
        # so no archive can be older than it and there is nothing to delete.
        return result
    for archive in _archives(events_dir()):
        if archive.day < cutoff:
            _remove(archive, result)
    return result


def measure_event_archives() -> ArchiveUsage:
    """Count the archive files, their bytes and the oldest date (read-only)."""
    files = 0
    total = 0
    oldest: date | None = None
    for archive in _archives(events_dir()):
        size = _regular_file_size(archive.path)
        if size is None:
            continue
        files += 1
        total += size
        if oldest is None or archive.day < oldest:
            oldest = archive.day
    return ArchiveUsage(files=files, bytes=total, oldest=oldest)


def auto_sweep_event_archives(
    config: OrchestratorConfig, *, now: datetime | None = None
) -> SweepResult | None:
    """Run one sweep if retention is on and the interval has passed.

    None means disabled (``event_archive_retention_days: 0``), not yet due, or
    the run failed. A failure is logged and recorded in the sidecar, never
    raised, so the dispatch loop keeps ticking.
    """
    days = config.event_archive_retention_days
    if days == 0:
        return None
    run_at = now or datetime.now(UTC)
    last = read_sweep_status()
    if not is_due(last.last_run_at if last else None, SWEEP_INTERVAL, run_at):
        return None

    try:
        result = sweep_event_archives(days, run_at)
    except (OSError, ValueError) as exc:
        _log.warning(
            "event archive sweep failed (%s); will retry next interval",
            type(exc).__name__,
        )
        write_sidecar(
            _STATUS_FILENAME,
            ArchiveSweepStatus(
                last_run_at=run_at,
                status="failed",
                retention_days=days,
                error=f"{type(exc).__name__}: {exc}",
            ),
            _log,
        )
        return None

    write_sidecar(
        _STATUS_FILENAME,
        ArchiveSweepStatus(
            last_run_at=run_at,
            status="ok",
            removed_files=result.removed_files,
            freed_bytes=result.freed_bytes,
            errors=result.errors,
            retention_days=days,
        ),
        _log,
    )
    if result.removed_files:
        _log.info(
            "event archive sweep removed %d files (%d bytes)",
            result.removed_files,
            result.freed_bytes,
        )
    return result


@dataclass(frozen=True)
class EventHistory:
    """Events read back for ``cw usage-report --flow`` (#4244).

    ``events`` holds the in-window events of the selected clients, oldest first.
    ``oldest`` is the earliest ``created_at`` over every parsed event, taken
    before the window and client filters, so a caller can tell whether the
    history reaches back to the window start. ``spawned_session_ids`` holds the
    ``session_id`` of every ``session.spawned`` event of the selected clients,
    whatever its time, so a spawn recorded just after the window end still
    matches its session.
    """

    events: tuple[OrchestratorEvent, ...]
    oldest: datetime | None
    spawned_session_ids: frozenset[str]


def _utc(value: datetime) -> datetime:
    """UTC form of *value*; a naive value is read as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def read_event_history(
    *,
    since: datetime,
    until: datetime,
    client_names: frozenset[str] | None,
) -> EventHistory:
    """Read the live inbox, then the dated archives from ``since``'s date on.

    The inbox is read first, under its lock, so an event the auto-prune moves
    into today's archive meanwhile is still found in that archive. Events are
    deduplicated by id. Archives dated before ``since`` hold only events pruned
    before that day, so they are skipped. *client_names* ``None`` keeps every
    client. A torn trailing line is skipped; interior corruption raises
    ``ValueError``, as :func:`cw.events.read_events` does.
    """
    start, end = _utc(since), _utc(until)
    by_id: dict[str, OrchestratorEvent] = {}
    for event in read_events():
        by_id.setdefault(event.id, event)
    for archive in _archives(events_dir()):
        if archive.day < start.date():
            continue
        for event in _parse_lines(archive.path.read_text().splitlines()):
            by_id.setdefault(event.id, event)
    parsed = list(by_id.values())

    def selected(event: OrchestratorEvent) -> bool:
        return client_names is None or event.payload.get("client") in client_names

    spawned = frozenset(
        sid
        for event in parsed
        if event.type is OrchestratorEventType.SESSION_SPAWNED and selected(event)
        if isinstance(sid := event.payload.get("session_id"), str)
    )
    in_window = sorted(
        (e for e in parsed if selected(e) and start <= _utc(e.created_at) < end),
        key=lambda e: _utc(e.created_at),
    )
    return EventHistory(
        events=tuple(in_window),
        oldest=min((_utc(e.created_at) for e in parsed), default=None),
        spawned_session_ids=spawned,
    )
