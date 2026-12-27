"""Tests for the retired worker guard hook commands (#4596, RFC 0028 G1).

A worker started before the upgrade keeps the ``settings.local.json`` it was
spawned with, and calls the installed ``cw`` by name on every tool call. An
unknown command exits 2, which Claude Code reads as "block this call", so the
removed names must still resolve to a command that exits 0.

:data:`_OLD_PRE_TOOL_USE` is copied from a real worker's settings file written
by the release before the removal. It is a literal on purpose: deriving it from
the current template would test the new settings, not the old ones.

The Agent payload is the redacted capture in
``tests/test_cli_agent_spawn_stamp.py``. The Bash and Monitor payloads reuse its
envelope; ``command`` and ``run_in_background`` are the tools' own parameters.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from cw.config import load_orchestrator_config
from cw.exceptions import ConfigValidationError
from tests._shared.stop_hook_context import (
    _invoke_hook_command,
    _read_stamp,
    _write_global_toggle,
    _write_hook_context_file,
)
from tests.test_cli_agent_spawn_stamp import _PRE_PAYLOAD

if TYPE_CHECKING:
    from pathlib import Path

# (matcher, commands) for each PreToolUse entry, in the order it was written.
_OLD_PRE_TOOL_USE: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Bash",
        (
            "cw guard-cwd",
            "cw guard-busy-wait",
            "cw background-tool-guard-pre",
            "cw guard-hook-install",
            "cw guard-git-stash",
            "cw guard-host-kill",
        ),
    ),
    ("^(Agent|Task)$", ("cw agent-spawn-pre",)),
    ("Monitor", ("cw background-tool-guard-pre",)),
)
_RETIRED = _OLD_PRE_TOOL_USE[0][1]
_OLD_HOOKS = [
    (matcher, command)
    for matcher, commands in _OLD_PRE_TOOL_USE
    for command in commands
]
_REMOVED_KEYS = (
    ("busy_wait_guard_enabled", "true"),
    ("busy_wait_guard_repeat_threshold", "3"),
    ("busy_wait_guard_window_seconds", "300"),
    ("background_tool_guard_enabled", "true"),
)

# Every old Bash guard refused some part of this call.
_REFUSED_BASH: dict[str, object] = {
    "command": "git stash; pkill -f pytest; pre-commit install",
    "run_in_background": True,
}
_TOOL_CALLS: dict[str, dict[str, object]] = {
    "Bash": {"tool_name": "Bash", "tool_input": _REFUSED_BASH},
    "Monitor": {
        "tool_name": "Monitor",
        "tool_input": {"command": "tail -f /tmp/redacted/tasks/x.output"},
    },
    "^(Agent|Task)$": {},
}


def _worktree(tmp_path: Path) -> Path:
    """A headless worker homed on its own workspace, which ``guard-cwd`` refused."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _write_hook_context_file(worktree, workspace_path=worktree, headless=True)
    return worktree


def _payload(matcher: str, worktree: Path) -> dict[str, object]:
    return {**_PRE_PAYLOAD, "cwd": str(worktree), **_TOOL_CALLS[matcher]}


def _run_old_hooks(worktree: Path) -> None:
    for matcher, command in _OLD_HOOKS:
        result = _invoke_hook_command(
            command.removeprefix("cw "), _payload(matcher, worktree)
        )
        assert result.exit_code == 0, (command, result.output)
        assert result.output == "", command


def test_old_worker_settings_allow_every_tool_call(tmp_path: Path) -> None:
    worktree = _worktree(tmp_path)

    _run_old_hooks(worktree)

    # The one surviving hook still does its job.
    assert _read_stamp(worktree)["unresolved_count"] == 1


@pytest.mark.parametrize(("key", "value"), _REMOVED_KEYS)
def test_old_worker_settings_survive_a_config_that_no_longer_loads(
    tmp_path: Path, tmp_config_dir: Path, key: str, value: str
) -> None:
    """A running worker is not blocked while the operator still has the old keys."""
    _write_global_toggle(tmp_config_dir, key, value)
    with pytest.raises(ConfigValidationError):
        load_orchestrator_config()
    worktree = _worktree(tmp_path)

    _run_old_hooks(worktree)

    assert _read_stamp(worktree)["unresolved_count"] == 1


@pytest.mark.parametrize("command", _RETIRED)
def test_retired_command_ignores_unreadable_input(command: str) -> None:
    from click.testing import CliRunner

    from cw.cli import main

    result = CliRunner().invoke(main, [command.removeprefix("cw ")], input="not json")

    assert result.exit_code == 0
    assert result.output == ""


def test_retired_command_exits_0_as_a_real_process(tmp_path: Path) -> None:
    worktree = _worktree(tmp_path)

    proc = subprocess.run(
        [sys.executable, "-m", "cw", "guard-host-kill"],
        input=json.dumps(_payload("Bash", worktree)),
        capture_output=True,
        text=True,
        check=False,
    )

    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
