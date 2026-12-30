"""Tests for cw.doctor.worktree_setup (#4389)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.config import load_clients
from cw.doctor import run_doctor
from cw.doctor.worktree_setup import _check_worktree_setup_failures
from cw.worktree_setup import record_setup
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.git_repos import git_in
from tests._shared.setup_commands import _py

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.worktree_setup import SetupRecordOutcome

_COMMANDS = [["setup"]]


def _record(
    client: str,
    *outcomes: SetupRecordOutcome,
    exit_status: int = 1,
    detail: str = "it broke",
) -> None:
    for outcome in outcomes:
        failed = outcome == "failed"
        assert record_setup(
            client,
            "/trees/agent",
            outcome,
            exit_status=exit_status if failed else None,
            detail=detail if failed else None,
        )


@pytest.fixture
def _clients(tmp_path: Path) -> None:
    write_clients_yaml(
        ClientSpec("a", tmp_path / "a", extra={"worktree_setup": _COMMANDS}),
        ClientSpec("b", tmp_path / "b", extra={"worktree_setup": _COMMANDS}),
        ClientSpec("unset", tmp_path / "unset"),
        ensure_workspaces=True,
    )


def test_two_cli_failures_in_different_trees_warn_once(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    repo = make_git_repo("repo-a")
    commands = [_py("raise SystemExit(7)")]
    write_clients_yaml(ClientSpec("a", repo, extra={"worktree_setup": commands}))
    for name in ("agent-1", "agent-2"):
        git_in(repo, "worktree", "add", "--detach", str(tmp_path / name))
        monkeypatch.chdir(tmp_path / name)
        result = CliRunner().invoke(main, ["worktree", "setup", "-c", "a"])
        assert result.exit_code == 1

    (check,) = _check_worktree_setup_failures(load_clients())

    assert (check.name, check.ok, check.warn) == ("worktree-setup/a", True, True)
    assert "client 'a'" in check.detail
    assert "exit status 1" in check.detail
    assert "command 1/1" in check.detail
    assert str(tmp_path / "agent-2") in check.detail


@pytest.mark.usefixtures("_clients")
def test_the_latest_failure_is_the_one_named() -> None:
    _record("a", "failed", exit_status=1, detail="older cause")
    _record("a", "failed", exit_status=3, detail="newer cause")

    (check,) = _check_worktree_setup_failures(load_clients())

    assert "exit status 3" in check.detail
    assert "newer cause" in check.detail
    assert "older cause" not in check.detail


@pytest.mark.usefixtures("_clients")
@pytest.mark.parametrize(
    "outcomes",
    [
        (),
        ("failed",),
        ("failed", "ready", "failed"),
        ("failed", "failed", "ready"),
        ("started", "failed", "started"),
    ],
)
def test_no_warning_without_two_consecutive_failures(
    outcomes: tuple[SetupRecordOutcome, ...],
) -> None:
    _record("a", *outcomes)

    assert _check_worktree_setup_failures(load_clients()) == []


@pytest.mark.usefixtures("_clients")
def test_one_failure_each_for_two_clients_is_not_two_in_a_row() -> None:
    _record("a", "failed")
    _record("b", "failed")

    assert _check_worktree_setup_failures(load_clients()) == []


@pytest.mark.usefixtures("_clients")
def test_started_events_do_not_break_the_streak() -> None:
    _record("a", "started", "failed", "started", "failed", "started")

    assert len(_check_worktree_setup_failures(load_clients())) == 1


@pytest.mark.usefixtures("_clients")
def test_client_without_the_setting_emits_nothing() -> None:
    _record("unset", "failed", "failed")

    assert _check_worktree_setup_failures(load_clients()) == []


@pytest.mark.usefixtures("_clients")
def test_run_doctor_lists_the_warning() -> None:
    _record("a", "failed", "failed")

    assert "worktree-setup/a" in [check.name for check in run_doctor().checks]
