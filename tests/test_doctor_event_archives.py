"""Tests for cw.doctor.event_archives -- the event-archives check (#4026).

The ``run_doctor()`` registration and ``--json`` cases live in
``tests/test_doctor.py`` (``_stub_claude_version_ok`` is private to that file).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from freezegun import freeze_time

from cw.config import state_dir
from cw.doctor._shared import CheckResult
from cw.doctor.event_archives import _check_event_archives
from cw.event_archive_retention import ArchiveSweepStatus
from cw.models import OrchestratorConfig

_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _write_status(**overrides: object) -> None:
    fields: dict[str, object] = {
        "last_run_at": _NOW - timedelta(minutes=14),
        "status": "ok",
        "removed_files": 1,
        "freed_bytes": 3_200_000,
        "retention_days": 30,
    }
    fields.update(overrides)
    status = ArchiveSweepStatus.model_validate(fields)
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "event_archive_retention.json").write_text(status.model_dump_json())


def _patch_config(monkeypatch: pytest.MonkeyPatch, config: OrchestratorConfig) -> None:
    monkeypatch.setattr("cw.doctor._shared.load_orchestrator_config", lambda: config)


def _check() -> CheckResult:
    with freeze_time(_NOW):
        return _check_event_archives()


class TestCheckEventArchives:
    def test_no_archive_dir(self, tmp_events_dir: Path) -> None:
        tmp_events_dir.rmdir()

        result = _check()

        assert result.name == "event-archives"
        assert result.ok is True
        assert result.warn is False
        assert result.detail == "0 files; retention 30d; last sweep: not run yet"

    def test_reports_files_size_oldest_and_last_sweep(
        self, tmp_events_dir: Path
    ) -> None:
        (tmp_events_dir / "inbox.2026-11-01.jsonl").write_text("a" * 400_000)
        (tmp_events_dir / "inbox.2026-11-20.jsonl").write_text("b" * 100_000)
        _write_status()

        result = _check()

        assert result.ok is True
        assert result.warn is False
        assert result.detail == (
            "2 files, 0.5 MB, oldest 2026-11-01; retention 30d;"
            " last sweep 14m ago removed 1 (3.2 MB)"
        )

    def test_failed_sweep_warns(self, tmp_events_dir: Path) -> None:
        _write_status(status="failed", removed_files=0, error="OSError: denied")

        result = _check()

        assert result.ok is True
        assert result.warn is True
        assert "last sweep 14m ago FAILED: OSError: denied" in result.detail

    def test_disabled_retention_is_stated(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_events_dir / "inbox.2020-01-01.jsonl").write_text("{}\n")
        _patch_config(monkeypatch, OrchestratorConfig(event_archive_retention_days=0))

        result = _check()

        assert result.ok is True
        assert result.warn is False
        assert "retention disabled (event_archive_retention_days: 0)" in result.detail
        assert "oldest 2020-01-01" in result.detail

    def test_partial_sweep_errors_are_reported(self, tmp_events_dir: Path) -> None:
        _write_status(errors=2)

        result = _check()

        assert result.warn is False
        assert result.detail.endswith("removed 1 (3.2 MB), 2 could not be removed")

    def test_unreadable_events_dir_is_reported(self, tmp_events_dir: Path) -> None:
        tmp_events_dir.rmdir()
        tmp_events_dir.write_text("not a directory")

        result = _check()

        assert result.ok is True
        assert result.detail.startswith("archives unreadable (NotADirectoryError)")
