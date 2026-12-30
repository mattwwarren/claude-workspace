"""Tests for cw.event_archive_retention -- the event-archive sweep (#4026)."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from freezegun import freeze_time

from cw._lock_guard import held_locks
from cw.config import state_dir
from cw.event_archive_retention import (
    ARCHIVE_NAME_RE,
    SWEEP_INTERVAL,
    ArchiveSweepStatus,
    ArchiveUsage,
    EventHistory,
    SweepResult,
    auto_sweep_event_archives,
    measure_event_archives,
    read_event_history,
    read_sweep_status,
    sweep_event_archives,
)
from cw.events import _archive_path_for_today
from cw.models import OrchestratorConfig
from tests._shared.flow_builders import (
    BEFORE_WINDOW,
    WINDOW_END,
    WINDOW_START,
    _archive,
    constraint,
    jsonl,
    requeued,
    resolution,
    spawned,
)

_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
_SIDECAR = "event_archive_retention.json"


def _names(events_dir: Path) -> set[str]:
    return {p.name for p in events_dir.iterdir()}


class TestSweepBoundary:
    def test_cutoff_matches_manual_cleanup(self, tmp_events_dir: Path) -> None:
        old = _archive(tmp_events_dir, "2026-10-30", "x" * 10)
        kept = _archive(tmp_events_dir, "2026-10-31")
        today = _archive(tmp_events_dir, "2026-11-30")

        result = sweep_event_archives(30, _NOW)

        assert not old.exists()
        assert kept.exists()
        assert today.exists()
        assert result.removed_files == 1
        assert result.freed_bytes == 10
        assert result.errors == 0

    def test_naive_now_is_treated_as_utc(self, tmp_events_dir: Path) -> None:
        old = _archive(tmp_events_dir, "2026-10-30")

        sweep_event_archives(30, _NOW.replace(tzinfo=None))

        assert not old.exists()

    def test_zero_days_deletes_nothing(self, tmp_events_dir: Path) -> None:
        _archive(tmp_events_dir, "2020-01-01")

        result = sweep_event_archives(0, _NOW)

        assert result.removed_files == 0
        assert "inbox.2020-01-01.jsonl" in _names(tmp_events_dir)

    def test_missing_events_dir_is_a_noop(self, tmp_events_dir: Path) -> None:
        tmp_events_dir.rmdir()

        result = sweep_event_archives(30, _NOW)

        assert result.removed_files == 0

    @pytest.mark.parametrize(
        "days",
        [10**7, 10**10],
        ids=["subtract-overflows", "timedelta-overflows"],
    )
    def test_overflowing_retention_deletes_nothing(
        self, tmp_events_dir: Path, days: int
    ) -> None:
        old = _archive(tmp_events_dir, "2020-01-01")

        result = sweep_event_archives(days, _NOW)

        assert old.exists()
        assert result.removed_files == 0
        assert result.errors == 0


class TestSweepNeverTouches:
    def test_non_archive_names_and_symlinks_survive(self, tmp_events_dir: Path) -> None:
        for name in (
            "inbox.jsonl",
            ".inbox.lock",
            "inbox.bad.jsonl",
            "inbox.2026-13-45.jsonl",
            "sessions.2026-01-01.json",
        ):
            (tmp_events_dir / name).write_text("{}\n")
        (tmp_events_dir / "cursors").mkdir()
        (tmp_events_dir / "cursors" / "c.json").write_text("{}")
        target = tmp_events_dir / "target.txt"
        target.write_text("keep me")
        (tmp_events_dir / "inbox.2020-01-01.jsonl").symlink_to(target)
        (tmp_events_dir / "inbox.2020-01-02.jsonl").mkdir()
        before = _names(tmp_events_dir)

        result = sweep_event_archives(1, _NOW)

        assert _names(tmp_events_dir) == before
        assert target.read_text() == "keep me"
        assert result.removed_files == 0

    def test_session_store_archives_survive(self, tmp_events_dir: Path) -> None:
        session_archive = state_dir() / "sessions.2020-01-01.json"
        session_archive.write_text("{}")
        _archive(tmp_events_dir, "2020-01-01")

        sweep_event_archives(1, _NOW)

        assert session_archive.exists()
        assert "inbox.2020-01-01.jsonl" not in _names(tmp_events_dir)


class TestSweepErrors:
    def test_per_file_oserror_is_counted_and_sweep_continues(
        self,
        tmp_events_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        stuck = _archive(tmp_events_dir, "2020-01-01")
        gone = _archive(tmp_events_dir, "2020-01-02")
        real_unlink = Path.unlink

        def _unlink(self: Path, missing_ok: bool = False) -> None:
            if self.name == stuck.name:
                msg = "denied"
                raise PermissionError(msg)
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _unlink)

        with caplog.at_level("WARNING"):
            result = sweep_event_archives(1, _NOW)

        assert stuck.exists()
        assert not gone.exists()
        assert result.errors == 1
        assert result.removed_files == 1
        assert any(stuck.name in r.getMessage() for r in caplog.records)

    def test_file_vanishing_before_unlink_is_ignored(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _archive(tmp_events_dir, "2020-01-01")

        def _unlink(self: Path, missing_ok: bool = False) -> None:
            raise FileNotFoundError(self.name)

        monkeypatch.setattr(Path, "unlink", _unlink)

        result = sweep_event_archives(1, _NOW)

        assert result.errors == 0
        assert result.removed_files == 0

    def test_file_vanishing_before_lstat_is_ignored(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _archive(tmp_events_dir, "2020-01-01")

        def _lstat(path: Path) -> os.stat_result:
            raise FileNotFoundError(str(path))

        monkeypatch.setattr("cw.event_archive_retention._lstat", _lstat)

        result = sweep_event_archives(1, _NOW)

        assert result.errors == 0
        assert result.removed_files == 0
        assert "inbox.2020-01-01.jsonl" in _names(tmp_events_dir)

    def test_unreadable_lstat_counts_an_error(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _archive(tmp_events_dir, "2020-01-01")

        def _lstat(path: Path) -> os.stat_result:
            raise PermissionError(str(path))

        monkeypatch.setattr("cw.event_archive_retention._lstat", _lstat)

        result = sweep_event_archives(1, _NOW)

        assert result.errors == 1
        assert result.removed_files == 0


class TestMeasure:
    def test_counts_size_and_oldest(self, tmp_events_dir: Path) -> None:
        _archive(tmp_events_dir, "2026-11-02", "a" * 5)
        _archive(tmp_events_dir, "2026-11-01", "b" * 7)
        (tmp_events_dir / "inbox.jsonl").write_text("not an archive")

        usage = measure_event_archives()

        assert usage == ArchiveUsage(files=2, bytes=12, oldest=date(2026, 11, 1))

    def test_missing_dir_measures_empty(self, tmp_events_dir: Path) -> None:
        tmp_events_dir.rmdir()

        assert measure_event_archives() == ArchiveUsage(files=0, bytes=0, oldest=None)

    def test_vanished_file_is_skipped(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _archive(tmp_events_dir, "2026-11-01")

        def _lstat(path: Path) -> os.stat_result:
            raise FileNotFoundError(str(path))

        monkeypatch.setattr("cw.event_archive_retention._lstat", _lstat)

        assert measure_event_archives() == ArchiveUsage(files=0, bytes=0, oldest=None)


class TestAutoSweep:
    def test_disabled_does_nothing(self, tmp_events_dir: Path) -> None:
        old = _archive(tmp_events_dir, "2020-01-01")

        result = auto_sweep_event_archives(
            OrchestratorConfig(event_archive_retention_days=0), now=_NOW
        )

        assert result is None
        assert old.exists()
        assert read_sweep_status() is None

    def test_due_run_sweeps_and_records_ok(
        self, tmp_events_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _archive(tmp_events_dir, "2020-01-01", "abc")

        with caplog.at_level("INFO", logger="cw.event_archive_retention"):
            result = auto_sweep_event_archives(OrchestratorConfig(), now=_NOW)

        assert "removed 1 files (3 bytes)" in caplog.text
        assert result is not None
        assert result.removed_files == 1
        status = read_sweep_status()
        assert status == ArchiveSweepStatus(
            last_run_at=_NOW,
            status="ok",
            removed_files=1,
            freed_bytes=3,
            retention_days=30,
        )

    def test_overflowing_retention_days_records_ok_and_does_not_raise(
        self, tmp_events_dir: Path
    ) -> None:
        old = _archive(tmp_events_dir, "2020-01-01")

        result = auto_sweep_event_archives(
            OrchestratorConfig(event_archive_retention_days=10**7), now=_NOW
        )

        assert result == SweepResult()
        assert old.exists()
        status = read_sweep_status()
        assert status is not None
        assert status.status == "ok"
        assert status.removed_files == 0
        assert status.retention_days == 10**7

    def test_default_now_is_the_clock(self, tmp_events_dir: Path) -> None:
        with freeze_time(_NOW):
            auto_sweep_event_archives(OrchestratorConfig())

        status = read_sweep_status()
        assert status is not None
        assert status.last_run_at == _NOW

    def test_throttle_within_the_interval(self, tmp_events_dir: Path) -> None:
        config = OrchestratorConfig()
        auto_sweep_event_archives(config, now=_NOW)
        late = _archive(tmp_events_dir, "2020-01-01")

        within = auto_sweep_event_archives(
            config, now=_NOW + SWEEP_INTERVAL - timedelta(seconds=1)
        )

        assert within is None
        assert late.exists()

        after = auto_sweep_event_archives(config, now=_NOW + SWEEP_INTERVAL)

        assert after is not None
        assert not late.exists()

    def test_future_last_run_is_due(self, tmp_events_dir: Path) -> None:
        config = OrchestratorConfig()
        auto_sweep_event_archives(config, now=_NOW + timedelta(days=1))

        assert auto_sweep_event_archives(config, now=_NOW) is not None

    @pytest.mark.parametrize(
        "exc", [OSError("io"), ValueError("bad")], ids=["oserror", "valueerror"]
    )
    def test_failure_is_recorded_and_swallowed(
        self,
        tmp_events_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc: Exception,
    ) -> None:
        def _boom(_days: int, _now: datetime) -> None:
            raise exc

        monkeypatch.setattr("cw.event_archive_retention.sweep_event_archives", _boom)

        result = auto_sweep_event_archives(OrchestratorConfig(), now=_NOW)

        assert result is None
        status = read_sweep_status()
        assert status is not None
        assert status.status == "failed"
        assert status.error is not None
        assert status.error.startswith(type(exc).__name__)

    def test_unlistable_events_dir_records_failed(self, tmp_events_dir: Path) -> None:
        tmp_events_dir.rmdir()
        tmp_events_dir.write_text("not a directory")

        result = auto_sweep_event_archives(OrchestratorConfig(), now=_NOW)

        assert result is None
        status = read_sweep_status()
        assert status is not None
        assert status.status == "failed"

    def test_runs_with_no_guarded_lock(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        held: list[tuple[object, ...]] = []

        def _spy(_days: int, _now: datetime) -> SweepResult:
            held.append(tuple(held_locks()))
            return SweepResult()

        monkeypatch.setattr("cw.event_archive_retention.sweep_event_archives", _spy)

        auto_sweep_event_archives(OrchestratorConfig(), now=_NOW)

        assert held == [()]

    def test_corrupt_sidecar_reads_as_none(self, tmp_events_dir: Path) -> None:
        (state_dir() / _SIDECAR).write_text("{broken")

        assert read_sweep_status() is None


class TestWriterDrift:
    def test_archive_writer_name_matches_the_sweep_regex(
        self, tmp_events_dir: Path
    ) -> None:
        with freeze_time(_NOW):
            name = _archive_path_for_today().name

        match = ARCHIVE_NAME_RE.match(name)

        assert match is not None
        assert match.group(1) == "2026-11-30"


class TestReadEventHistory:
    """``read_event_history``: inbox plus dated archives for ``--flow`` (#4244)."""

    def _read(self, client_names: frozenset[str] | None = None) -> EventHistory:
        return read_event_history(
            since=WINDOW_START, until=WINDOW_END, client_names=client_names
        )

    def test_reads_archive_and_inbox_and_dedupes_by_id(
        self, tmp_events_dir: Path
    ) -> None:
        shared = requeued(event_id="dup0000000000001")
        _archive(tmp_events_dir, "2026-12-01", jsonl([shared, resolution()]))
        (tmp_events_dir / "inbox.jsonl").write_text(jsonl([shared, constraint()]))

        history = self._read()

        types = sorted(e.type.value for e in history.events)
        assert types == [
            "ticket.constraint_recorded",
            "ticket.requeued",
            "ticket.resolution_recorded",
        ]

    def test_filters_window_and_client_but_oldest_sees_everything(
        self, tmp_events_dir: Path
    ) -> None:
        early = requeued(at=BEFORE_WINDOW)
        late = requeued(at=WINDOW_END)
        other = requeued(client="client-b", at=BEFORE_WINDOW - timedelta(hours=1))
        kept = requeued()
        (tmp_events_dir / "inbox.jsonl").write_text(jsonl([early, late, other, kept]))

        history = self._read(frozenset({"client-a"}))

        assert [e.id for e in history.events] == [kept.id]
        assert history.oldest == BEFORE_WINDOW - timedelta(hours=1)

    def test_skips_archives_dated_before_the_window(self, tmp_events_dir: Path) -> None:
        _archive(tmp_events_dir, "2026-11-30", jsonl([requeued()]))

        history = self._read()

        assert history.events == ()
        assert history.oldest is None

    def test_keeps_a_spawn_recorded_after_the_window_end(
        self, tmp_events_dir: Path
    ) -> None:
        after = spawned("s-late", at=WINDOW_END + timedelta(minutes=1))
        foreign = spawned("s-other", client="client-b")
        (tmp_events_dir / "inbox.jsonl").write_text(jsonl([after, foreign]))

        history = self._read(frozenset({"client-a"}))

        assert history.spawned_session_ids == frozenset({"s-late"})
        assert history.events == ()

    def test_tolerates_a_torn_trailing_line(self, tmp_events_dir: Path) -> None:
        _archive(tmp_events_dir, "2026-12-02", jsonl([requeued()]) + '{"torn')

        assert len(self._read().events) == 1

    def test_raises_on_interior_corruption(self, tmp_events_dir: Path) -> None:
        _archive(tmp_events_dir, "2026-12-02", "{bad\n" + jsonl([requeued()]))

        with pytest.raises(ValueError, match="Expecting property name"):
            self._read()

    def test_no_files_is_empty(self, tmp_events_dir: Path) -> None:
        history = self._read()

        assert history == EventHistory(
            events=(), oldest=None, spawned_session_ids=frozenset()
        )
