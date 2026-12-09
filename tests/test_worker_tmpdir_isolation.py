"""Acceptance property for #2672/#4154: each daemon worker sees its own TMPDIR.

``claude --bg`` does not forward the caller's environment to the worker it
starts: the first spawn's environment seeds the long-lived supervisor, and every
later worker inherits that frozen value. Before #2672, ``_spawn_clean_env``
exported the *spawning* worktree's ``.cw/tmp`` as TMPDIR, so the first worktree
to seed the supervisor became every worker's TMPDIR, and removing it pulled the
scratch dir out from under the whole fleet.

#2672 moved the per-worker value into a project ``settings.local.json`` ``env``
block, which Claude Code ignores for TMPDIR/TMP/TEMP. #4154 passes it instead as
an inline ``--settings`` JSON argument on every ``claude --bg``. These tests
drive :meth:`cw.native_daemon.RealNativeDaemonClient.spawn_bg` against the shared
``claude`` shim and model the worker's effective TMPDIR as the supervisor's
seeded env overlaid by the worker's own ``--settings`` ``env``. That model
encodes the probe result recorded on #4154 (claude 2.1.340: an inline
``--settings`` env beats the supervisor's inherited TMPDIR, in the main session
and in subagents); it proves nothing about Claude Code by itself.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from cw.native_daemon import RealNativeDaemonClient, _spawn_clean_env
from tests._tool_fakes import GhReply, fake_claude_cli, prepend_to_path

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

    from tests._tool_fakes import RecordingShim


def _shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RecordingShim:
    """The shared ``claude`` shim on PATH, answering ``--bg`` with a short id."""
    shim = fake_claude_cli(
        tmp_path, default=GhReply(stdout="backgrounded · a1b2c3d4\n")
    )
    prepend_to_path(monkeypatch, shim.bin_dir)
    return shim


def _spawn(shim: RecordingShim, worktree: Path) -> list[str]:
    """Spawn one daemon worker on *worktree*; return the argv it was given."""
    RealNativeDaemonClient().spawn_bg(cwd=worktree, prompt="/auto-dev 4154")
    return shim.calls[-1]


def _effective_worker_tmpdir(supervisor_env: dict[str, str], argv: list[str]) -> str:
    """The TMPDIR a worker spawned with *argv* would see, under the probe's model.

    The supervisor's seeded env overlaid by the ``env`` object of the worker's
    own ``--settings`` JSON argument.
    """
    raw: object = json.loads(argv[argv.index("--settings") + 1])
    assert isinstance(raw, dict)
    block: object = raw.get("env", {})
    assert isinstance(block, dict)
    settings_env = {str(k): str(v) for k, v in block.items()}
    return {**supervisor_env, **settings_env}["TMPDIR"]


def _own_scratch(worktree: Path) -> str:
    return str(worktree.resolve() / ".cw" / "tmp")


def test_two_back_to_back_spawns_from_different_worktrees_each_see_their_own_tmpdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[[str], Path],
) -> None:
    shim = _shim(tmp_path, monkeypatch)
    wt_a = make_git_repo("wt-a")
    wt_b = make_git_repo("wt-b")

    argv_a = _spawn(shim, wt_a)
    supervisor_env = _spawn_clean_env(wt_a)
    argv_b = _spawn(shim, wt_b)

    assert _effective_worker_tmpdir(supervisor_env, argv_a) == _own_scratch(wt_a)
    assert _effective_worker_tmpdir(supervisor_env, argv_b) == _own_scratch(wt_b)


def test_spawn_order_does_not_change_per_worktree_tmpdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[[str], Path],
) -> None:
    shim = _shim(tmp_path, monkeypatch)
    wt_a = make_git_repo("wt-a")
    wt_b = make_git_repo("wt-b")

    argv_b = _spawn(shim, wt_b)
    supervisor_env = _spawn_clean_env(wt_b)
    argv_a = _spawn(shim, wt_a)

    assert _effective_worker_tmpdir(supervisor_env, argv_a) == _own_scratch(wt_a)
    assert _effective_worker_tmpdir(supervisor_env, argv_b) == _own_scratch(wt_b)


def test_removing_one_worktree_does_not_change_the_other_workers_tmpdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[[str], Path],
) -> None:
    shim = _shim(tmp_path, monkeypatch)
    wt_a = make_git_repo("wt-a")
    wt_b = make_git_repo("wt-b")

    _spawn(shim, wt_a)
    supervisor_env = _spawn_clean_env(wt_a)
    argv_b = _spawn(shim, wt_b)
    before = _effective_worker_tmpdir(supervisor_env, argv_b)
    resolved_a = wt_a.resolve()

    shutil.rmtree(wt_a)

    assert _effective_worker_tmpdir(supervisor_env, argv_b) == before
    assert before == _own_scratch(wt_b)
    assert Path(before).is_dir()
    supervisor_tmpdir = Path(supervisor_env["TMPDIR"])
    assert supervisor_tmpdir.is_dir()
    assert not supervisor_tmpdir.resolve().is_relative_to(resolved_a)
