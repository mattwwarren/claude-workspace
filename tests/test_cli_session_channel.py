"""``cw session-channel proxy``: wiring, and what cw does not configure (#4606)."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any

import click
import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.models import ClientConfig, SessionStatus
from cw.native_daemon import FakeNativeDaemonClient
from cw.session_resume_trigger import _resume_spawn_args
from cw.spawn import spawn_create_impl
from tests._cli_review_helpers import _write_session_context
from tests._shared.session_seeding import _make_daemon_session
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_HARNESS = "1f2e3d4c-5b6a-4798-8a9b-0c1d2e3f4a5b"
_SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
_PROJECT_ENV = "CLAUDE_PROJECT_DIR"


@pytest.fixture(autouse=True)
def _no_harness_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite may itself run inside a Claude session."""
    monkeypatch.delenv(_SESSION_ENV, raising=False)
    monkeypatch.delenv(_PROJECT_ENV, raising=False)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace the server; returns the keyword arguments of each run."""
    pytest.importorskip("mcp", reason="requires mcp extras: pip install 'cw[mcp]'")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "cw.session_inbox_mcp.run_proxy", lambda **kwargs: calls.append(kwargs)
    )
    return calls


def _worktree(tmp_path: Path, name: str, session_id: str | None) -> Path:
    root = tmp_path / name
    root.mkdir()
    if session_id is not None:
        _write_session_context(root, headless=True, session_id=session_id)
    return root


def _proxy_context_id(served: list[dict[str, Any]]) -> str | None:
    """Run the command and return what the context reader it passed reads."""
    result = CliRunner().invoke(main, ["session-channel", "proxy"])
    assert result.exit_code == 0, result.output
    (kwargs,) = served
    session_id: str | None = kwargs["read_context_session_id"]()
    return session_id


def test_proxy_wires_context_reader_and_env_session_id(
    served: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _worktree(tmp_path, "wt", "first000")
    monkeypatch.chdir(root)
    monkeypatch.setenv(_SESSION_ENV, _HARNESS)

    assert _proxy_context_id(served) == "first000"
    assert served[0]["harness_session_id"] == _HARNESS
    assert set(served[0]) == {"read_context_session_id", "harness_session_id"}
    # A reader, not a value: a rewritten context is seen.
    _write_session_context(root, headless=True, session_id="second00")
    assert served[0]["read_context_session_id"]() == "second00"


@pytest.mark.parametrize("value", [None, ""])
def test_proxy_passes_none_when_harness_id_is_absent_or_empty(
    served: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv(_SESSION_ENV, value)
    _proxy_context_id(served)
    assert served[0]["harness_session_id"] is None


def test_context_is_read_from_claude_project_dir_first(
    served: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_PROJECT_ENV, str(_worktree(tmp_path, "project", "project0")))
    monkeypatch.chdir(_worktree(tmp_path, "cwd", "fromcwd0"))
    assert _proxy_context_id(served) == "project0"


@pytest.mark.parametrize("value", [None, ""])
def test_context_falls_back_to_cwd_when_project_dir_is_unset(
    served: list[dict[str, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
) -> None:
    if value is not None:
        monkeypatch.setenv(_PROJECT_ENV, value)
    monkeypatch.chdir(_worktree(tmp_path, "cwd", "fromcwd0"))
    assert _proxy_context_id(served) == "fromcwd0"


def test_context_falls_back_to_cwd_when_project_dir_has_no_context(
    served: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_PROJECT_ENV, str(_worktree(tmp_path, "project", None)))
    monkeypatch.chdir(_worktree(tmp_path, "cwd", "fromcwd0"))
    assert _proxy_context_id(served) == "fromcwd0"


def test_proxy_without_mcp_extra_reports_install_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A None entry makes the import raise ImportError, as a missing extra does.
    monkeypatch.setitem(sys.modules, "cw.session_inbox_mcp", None)
    result = CliRunner().invoke(main, ["session-channel", "proxy"])
    assert result.exit_code == 1
    assert "Install cw[mcp] for the session inbox tools." in result.output


def test_session_channel_is_not_refused_in_a_dispatch_worker(
    served: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cw.cli._worker_guard import in_dispatch_worker

    monkeypatch.chdir(_worktree(tmp_path, "worker", "worker00"))
    assert in_dispatch_worker()
    assert _proxy_context_id(served) == "worker00"


def test_example_config_runs_session_channel_proxy() -> None:
    example = _REPO_ROOT / "config" / "cw-session.mcp.json.example"
    servers = json.loads(example.read_text(encoding="utf-8"))["mcpServers"]
    assert servers == {
        "cw-session": {"command": "cw", "args": ["session-channel", "proxy"]}
    }
    command: click.Command = main
    for name in servers["cw-session"]["args"]:
        assert isinstance(command, click.Group)
        found = command.get_command(click.Context(command), name)
        assert found is not None
        command = found
    assert command.params == []


def test_worker_launch_adds_no_channel_flag_mcp_server_or_allow_entry(
    tmp_config_dir: Path,
    sample_client: ClientConfig,
    make_git_repo: Callable[[str], Path],
) -> None:
    """Loading the server and allowing its tools stay the user's choice."""
    daemon = FakeNativeDaemonClient()
    worktree = make_git_repo("worktree-launch")
    spawn_create_impl(
        client=sample_client,
        worktree=worktree,
        prompt="Do the thing.",
        label=None,
        native_daemon=daemon,
    )
    paused = _make_daemon_session(
        status=SessionStatus.IDLE, claude_session_id=_HARNESS, worktree_path=worktree
    )
    resume_args, _mode = _resume_spawn_args(paused, sample_client)
    settings = (worktree / ".claude" / "settings.local.json").read_text()

    launch = json.dumps([daemon.spawn_extra_args, resume_args]) + settings
    for token in (
        "session-channel",
        "cw-session",
        "inbox_read",
        "--dangerously-load-development-channels",
    ):
        assert token not in launch
