"""Tests for .claude/scripts/utils/runtime_paths.py.

runtime_paths is a standalone utility module (not part of the cw package), so
it is loaded by path — same pattern as test_preflight.py.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

_RUNTIME_PATHS = (
    Path(__file__).resolve().parents[1]
    / ".claude"
    / "scripts"
    / "utils"
    / "runtime_paths.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "runtime_paths_under_test", _RUNTIME_PATHS
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestRepoRoot:
    def test_repo_root_exists(self) -> None:
        mod = _load()
        assert hasattr(mod, "repo_root"), "repo_root() must exist"

    def test_claude_dir_removed(self) -> None:
        mod = _load()
        assert not hasattr(mod, "claude_dir"), (
            "claude_dir() must not exist; repo_root() is the correct name"
        )

    def test_repo_root_contains_pyproject_toml(self) -> None:
        mod = _load()
        result: Path = mod.repo_root()
        assert isinstance(result, Path)
        assert (result / "pyproject.toml").exists(), (
            f"repo_root() must return a dir with pyproject.toml, got {result}"
        )

    def test_repo_root_is_directory(self) -> None:
        mod = _load()
        assert mod.repo_root().is_dir()

    def test_repo_root_raises_when_no_pyproject(self, ancestor_free_dir: Path) -> None:
        mod = _load()
        # Patch module __file__ to a path with no pyproject.toml ancestor
        mod.__file__ = str(
            ancestor_free_dir / "fake_scripts" / "utils" / "runtime_paths.py"
        )
        with pytest.raises(RuntimeError, match=r"pyproject\.toml"):
            mod.repo_root()


class TestReviewMonitorScriptPath:
    def test_env_override_respected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_script = tmp_path / "my_monitor.py"
        fake_script.touch()
        monkeypatch.setenv("GLOBAL_CLAUDE_REVIEW_MONITOR_SCRIPT", str(fake_script))
        mod = _load()
        assert mod.review_monitor_script_path() == fake_script

    def test_script_name_is_review_monitor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GLOBAL_CLAUDE_REVIEW_MONITOR_SCRIPT", raising=False)
        mod = _load()
        result: Path = mod.review_monitor_script_path()
        assert result.name == "review_monitor.py"

    def test_prefers_repo_script_when_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GLOBAL_CLAUDE_REVIEW_MONITOR_SCRIPT", raising=False)
        mod = _load()
        expected = mod.repo_root() / ".claude" / "scripts" / "review_monitor.py"
        assert expected.exists(), (
            "Test precondition: review_monitor.py must exist in .claude/scripts/"
        )
        assert mod.review_monitor_script_path() == expected

    def test_falls_back_to_claude_home_without_a_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GLOBAL_CLAUDE_REVIEW_MONITOR_SCRIPT", raising=False)
        monkeypatch.setenv("GLOBAL_CLAUDE_HOME", str(tmp_path / "claude-home"))
        mod = _load()

        def _no_checkout() -> Path:
            msg = "no pyproject.toml ancestor"
            raise RuntimeError(msg)

        monkeypatch.setattr(mod, "repo_root", _no_checkout)

        assert mod.review_monitor_script_path() == (
            tmp_path / "claude-home" / "scripts" / "review_monitor.py"
        )


_SCRIPTS_DIR = _RUNTIME_PATHS.parents[1]


def _has_checkout_above(path: Path) -> bool:
    return any(
        (parent / "pyproject.toml").exists()
        for parent in (path, *path.resolve().parents)
    )


def _checkout_free_base(tmp_path: Path) -> Path:
    """A directory with no ``pyproject.toml`` ancestor.

    A dispatched worker's ``TMPDIR`` lives inside its worktree, so ``tmp_path``
    can sit under a checkout; ``repo_root`` would then find it and the installed
    layout this test models would not be exercised.
    """
    root = Path(tmp_path.anchor)
    for candidate in (tmp_path, root / "var" / "tmp", root / "dev" / "shm"):
        if candidate.is_dir() and not _has_checkout_above(candidate):
            return candidate
    pytest.fail("no directory without a pyproject.toml ancestor to copy scripts into")


@pytest.fixture
def copied_scripts(tmp_path: Path) -> Iterator[Path]:
    """The shipped scripts tree copied where no checkout sits above it."""
    base = Path(tempfile.mkdtemp(dir=_checkout_free_base(tmp_path)))
    try:
        dest = base / "scripts"
        shutil.copytree(
            _SCRIPTS_DIR, dest, ignore=shutil.ignore_patterns("__pycache__")
        )
        yield dest
    finally:
        shutil.rmtree(base, ignore_errors=True)


class TestCopiedInstall:
    """A script installed as a copy under ``~/.claude/scripts`` imports cleanly."""

    def test_prep_pr_finalize_imports_outside_a_checkout(
        self, copied_scripts: Path
    ) -> None:
        env = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL"}
        }

        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                str(copied_scripts / "prep_pr_finalize.py"),
                "--help",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=copied_scripts.parent,
            check=False,
            timeout=60,
        )

        assert proc.returncode == 0, proc.stderr
        assert "Could not find repo root" not in proc.stderr


class TestUtilsInit:
    def test_repo_root_exported(self) -> None:
        content = (_RUNTIME_PATHS.parent / "__init__.py").read_text(encoding="utf-8")
        assert "repo_root" in content, "__init__.py must export repo_root"

    def test_claude_dir_not_exported(self) -> None:
        content = (_RUNTIME_PATHS.parent / "__init__.py").read_text(encoding="utf-8")
        assert "claude_dir" not in content, "__init__.py must not export claude_dir"
