"""Tests for cw.stage_verification.impl_plan_pin (#3920).

The pin and restore around the codex IMPL turn: ``.cw/plan.md`` is put back to
its pre-turn state so gate 2, the next run's fence and every later reader see the
plan cw approved. Plain ``tmp_path`` trees, no git.
"""

from __future__ import annotations

import os
import shutil
import threading
from typing import TYPE_CHECKING

import pytest

from cw.stage_verification.impl_block import IMPL_FAILED
from cw.stage_verification.impl_plan_pin import (
    PLAN_RELATIVE,
    PLAN_REVERTED_FRICTION_PREFIX,
    PlanPin,
    pin_plan,
    read_plan,
    restore_plan,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.stage_verification.impl_block import ImplBlock

_PLAN = "## Files Modified\n\n- src/a.py\n"
_EDITED = _PLAN + "- src/b.py\n"


def _plan(worktree: Path) -> Path:
    return worktree / PLAN_RELATIVE


def _seed(worktree: Path, text: str = _PLAN) -> None:
    _plan(worktree).parent.mkdir(parents=True, exist_ok=True)
    _plan(worktree).write_text(text, encoding="utf-8")


def _backups(worktree: Path) -> list[Path]:
    return sorted(_plan(worktree).parent.glob("plan.md.bak-*"))


def test_the_plan_path_is_the_worktree_relative_cw_plan() -> None:
    assert PLAN_RELATIVE == ".cw/plan.md"


class TestReadPlan:
    def test_is_none_when_absent_or_undecodable(self, tmp_path: Path) -> None:
        assert read_plan(tmp_path) is None
        _plan(tmp_path).parent.mkdir()
        _plan(tmp_path).write_bytes(b"\xff\xfe\x00bad")
        assert read_plan(tmp_path) is None

    def test_returns_the_text_otherwise(self, tmp_path: Path) -> None:
        _seed(tmp_path)
        assert read_plan(tmp_path) == _PLAN


class TestPinPlan:
    def test_returns_the_bytes_or_none_when_absent(self, tmp_path: Path) -> None:
        assert pin_plan(tmp_path) == PlanPin(link=None, data=None)
        _seed(tmp_path)
        assert pin_plan(tmp_path) == PlanPin(link=None, data=_PLAN.encode())

    def test_records_a_symlink_target_and_the_bytes_read_through_it(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "elsewhere.md"
        target.write_text(_PLAN, encoding="utf-8")
        _plan(tmp_path).parent.mkdir()
        _plan(tmp_path).symlink_to(target)

        assert pin_plan(tmp_path) == PlanPin(link=str(target), data=_PLAN.encode())

    def test_an_unreadable_plan_propagates_before_any_turn(
        self, tmp_path: Path
    ) -> None:
        _plan(tmp_path).mkdir(parents=True)
        with pytest.raises(IsADirectoryError):
            pin_plan(tmp_path)


class TestRestorePlan:
    def test_an_unchanged_plan_adds_no_token_and_no_backup(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        _seed(tmp_path)
        pinned = pin_plan(tmp_path)

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert tokens == []
        assert _backups(tmp_path) == []
        assert _plan(tmp_path).read_text(encoding="utf-8") == _PLAN

    def test_an_absent_plan_that_stays_absent_adds_no_token(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        pinned = pin_plan(tmp_path)

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert tokens == []
        assert not _plan(tmp_path).exists()

    def test_an_edited_plan_is_restored_and_the_edit_backed_up(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        _seed(tmp_path)
        pinned = pin_plan(tmp_path)
        _plan(tmp_path).write_text(_EDITED, encoding="utf-8")

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert _plan(tmp_path).read_text(encoding="utf-8") == _PLAN
        (backup,) = _backups(tmp_path)
        assert backup.read_text(encoding="utf-8") == _EDITED
        (token,) = tokens
        assert token.startswith(PLAN_REVERTED_FRICTION_PREFIX)
        assert token.endswith("(backup=ok)")

    def test_a_deleted_cw_directory_is_recreated(self, tmp_path: Path) -> None:
        tokens: list[str] = []
        _seed(tmp_path)
        pinned = pin_plan(tmp_path)
        shutil.rmtree(tmp_path / ".cw")

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert _plan(tmp_path).read_text(encoding="utf-8") == _PLAN
        assert tokens[0].endswith("(backup=none)")

    def test_a_plan_the_turn_created_is_removed(self, tmp_path: Path) -> None:
        tokens: list[str] = []
        pinned = pin_plan(tmp_path)
        _seed(tmp_path, _EDITED)

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert not _plan(tmp_path).exists()
        assert tokens[0].startswith(PLAN_REVERTED_FRICTION_PREFIX)

    def test_a_symlinked_plan_is_replaced_without_writing_or_copying_its_target(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        _seed(tmp_path)
        pinned = pin_plan(tmp_path)
        target = tmp_path / "outside.md"
        target.write_text("outside\n", encoding="utf-8")
        _plan(tmp_path).unlink()
        _plan(tmp_path).symlink_to(target)

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert not _plan(tmp_path).is_symlink()
        assert _plan(tmp_path).read_text(encoding="utf-8") == _PLAN
        assert target.read_text(encoding="utf-8") == "outside\n"
        assert _backups(tmp_path) == []
        assert tokens[0].endswith("(backup=none)")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_a_plan_the_turn_made_unreadable_is_restored(self, tmp_path: Path) -> None:
        tokens: list[str] = []
        _seed(tmp_path)
        pinned = pin_plan(tmp_path)
        _plan(tmp_path).chmod(0)

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert _plan(tmp_path).read_text(encoding="utf-8") == _PLAN
        assert len(tokens) == 1

    def test_a_symlink_to_identical_bytes_is_still_a_change(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        _seed(tmp_path)
        pinned = pin_plan(tmp_path)
        twin = tmp_path / "twin.md"
        twin.write_text(_PLAN, encoding="utf-8")
        _plan(tmp_path).unlink()
        _plan(tmp_path).symlink_to(twin)

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert not _plan(tmp_path).is_symlink()
        assert len(tokens) == 1

    def test_a_plan_symlinked_before_the_turn_is_left_alone_until_changed(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        original = tmp_path / "original.md"
        original.write_text(_PLAN, encoding="utf-8")
        other = tmp_path / "other.md"
        other.write_text(_EDITED, encoding="utf-8")
        _plan(tmp_path).parent.mkdir()
        _plan(tmp_path).symlink_to(original)
        pinned = pin_plan(tmp_path)

        assert restore_plan(tmp_path, pinned, tokens) is None
        assert _plan(tmp_path).is_symlink()
        assert tokens == []

        _plan(tmp_path).unlink()
        _plan(tmp_path).symlink_to(other)
        assert restore_plan(tmp_path, pinned, tokens) is None
        assert not _plan(tmp_path).is_symlink()
        assert _plan(tmp_path).read_text(encoding="utf-8") == _PLAN
        assert original.read_text(encoding="utf-8") == _PLAN
        assert other.read_text(encoding="utf-8") == _EDITED

    @pytest.mark.skipif(os.geteuid() == 0, reason="root searches any directory")
    def test_a_cw_directory_the_turn_made_unsearchable_is_impl_failed(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        _seed(tmp_path)
        pinned = pin_plan(tmp_path)
        _plan(tmp_path).write_text(_EDITED, encoding="utf-8")
        cw_dir = _plan(tmp_path).parent
        mode = cw_dir.stat().st_mode
        cw_dir.chmod(0)
        try:
            block = restore_plan(tmp_path, pinned, tokens)
        finally:
            cw_dir.chmod(mode)

        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "could not restore" in block.details
        assert tokens == []

    @pytest.mark.parametrize("pinned_text", [_PLAN, None])
    def test_a_fifo_at_the_plan_path_is_replaced_without_blocking(
        self, tmp_path: Path, pinned_text: str | None
    ) -> None:
        tokens: list[str] = []
        if pinned_text is not None:
            _seed(tmp_path, pinned_text)
        pinned = pin_plan(tmp_path)
        _plan(tmp_path).unlink(missing_ok=True)
        _plan(tmp_path).parent.mkdir(exist_ok=True)
        os.mkfifo(_plan(tmp_path))
        results: list[ImplBlock | None] = []
        # Reading a FIFO with no writer blocks for ever; a daemon thread lets
        # a regression fail the test instead of hanging the suite.
        worker = threading.Thread(
            target=lambda: results.append(restore_plan(tmp_path, pinned, tokens)),
            daemon=True,
        )
        worker.start()
        worker.join(timeout=5)

        assert not worker.is_alive()
        assert results == [None]
        assert not _plan(tmp_path).is_fifo()
        assert read_plan(tmp_path) == pinned_text
        (token,) = tokens
        assert token.startswith(PLAN_REVERTED_FRICTION_PREFIX)
        assert token.endswith("(backup=none)")

    @pytest.mark.parametrize("pinned_text", [_PLAN, None])
    def test_a_directory_at_the_plan_path_is_impl_failed(
        self, tmp_path: Path, pinned_text: str | None
    ) -> None:
        tokens: list[str] = []
        if pinned_text is not None:
            _seed(tmp_path, pinned_text)
        pinned = pin_plan(tmp_path)
        _plan(tmp_path).unlink(missing_ok=True)
        _plan(tmp_path).parent.mkdir(exist_ok=True)
        _plan(tmp_path).mkdir()

        block = restore_plan(tmp_path, pinned, tokens)

        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "could not restore" in block.details
        assert "Nothing was committed or pushed" in block.details
        assert tokens == []

    def test_a_symlinked_cw_directory_is_impl_failed_and_the_target_is_untouched(
        self, tmp_path: Path
    ) -> None:
        tokens: list[str] = []
        real = tmp_path / "real-cw"
        real.mkdir()
        (real / "plan.md").write_text(_PLAN, encoding="utf-8")
        (tmp_path / ".cw").symlink_to(real)
        pinned = pin_plan(tmp_path)
        (real / "plan.md").write_text(_EDITED, encoding="utf-8")

        block = restore_plan(tmp_path, pinned, tokens)

        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "could not restore" in block.details
        assert (real / "plan.md").read_text(encoding="utf-8") == _EDITED
        assert sorted(p.name for p in real.iterdir()) == ["plan.md"]
        assert tokens == []
