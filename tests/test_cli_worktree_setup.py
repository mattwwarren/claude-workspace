"""``cw worktree setup``: a reviewer prepares its own isolation worktree (#4389).

Real git repositories, linked worktrees and subprocesses throughout.
"""

from __future__ import annotations

import json
import shutil
import sys
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.cli.worktree import _rev_parse_path, _setup_refusal
from cw.events import read_events
from cw.models import ClientConfig, OrchestratorEventType
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.git_repos import git_in
from tests._shared.setup_commands import _append, _order, _py

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import Result

_EXIT_FAILED = 1
_EXIT_REFUSED = 3
_PRINTED = "hunter2-token"
_RUNNER = "cw.worktree_setup.run_declared_command"


class _Repo:
    """One client's repository, with linked worktrees on demand."""

    def __init__(self, name: str, root: Path) -> None:
        self.name = name
        self.root = root
        self.commands: list[list[str]] = []

    def worktree(self, name: str) -> Path:
        path = self.root.parent / name
        git_in(self.root, "worktree", "add", "--detach", str(path))
        return path

    def spec(self) -> ClientSpec:
        return ClientSpec(self.name, self.root, extra={"worktree_setup": self.commands})


@pytest.fixture
def repo(make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> _Repo:
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    return _Repo("a", make_git_repo("repo-a"))


@pytest.fixture
def tree(repo: _Repo, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A linked worktree of client ``a``, which is also the current directory."""
    path = repo.worktree("agent-1")
    monkeypatch.chdir(path)
    return path


def _configure(repo: _Repo, *commands: list[str]) -> None:
    repo.commands = list(commands)
    write_clients_yaml(repo.spec())


def _setup(client: str = "a", *flags: str) -> Result:
    return CliRunner().invoke(main, ["worktree", "setup", "-c", client, *flags])


def _printed(result: Result) -> dict[str, object]:
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def _events() -> list[dict[str, object]]:
    events = read_events(event_types=[OrchestratorEventType.WORKTREE_SETUP])
    return [event.payload for event in events]


def _outcomes() -> list[object]:
    return [payload["outcome"] for payload in _events()]


# --- not configured, success and the marker --------------------------------


def test_unset_setting_does_nothing(repo: _Repo, tree: Path) -> None:
    _configure(repo)

    result = _setup()

    assert result.exit_code == 0
    assert _printed(result) == {
        "state": "not_configured",
        "detail": None,
        "recorded": False,
    }
    assert not (tree / ".cw").exists()
    assert _events() == []


def test_unset_setting_makes_no_refusal_check(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo)
    monkeypatch.chdir(repo.root)

    assert _printed(_setup())["state"] == "not_configured"


@pytest.mark.parametrize("subdirectory", [".", "src/deep"])
def test_commands_run_in_order_at_the_worktree_root(
    repo: _Repo, tree: Path, monkeypatch: pytest.MonkeyPatch, subdirectory: str
) -> None:
    (tree / subdirectory).mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tree / subdirectory)
    _configure(repo, _append("one:"), _append("two:"))

    result = _setup()

    assert result.exit_code == 0
    assert _printed(result) == {"state": "ready", "detail": None, "recorded": True}
    assert _order(tree) == [f"one:{tree}", f"two:{tree}"]
    assert (tree / ".cw" / "worktree-setup.done").is_file()
    started, ready = _events()
    assert started == {
        "client": "a",
        "worktree": str(tree),
        "outcome": "started",
        "exit_status": None,
        "detail": None,
    }
    assert ready == {**started, "outcome": "ready", "exit_status": 0}


def test_second_run_skips_until_the_commands_change(repo: _Repo, tree: Path) -> None:
    _configure(repo, _append("one:"))
    _setup()
    second = _setup()

    assert second.exit_code == 0
    assert _printed(second)["state"] == "ready"
    assert len(_order(tree)) == 1

    _configure(repo, _append("changed:"))
    _setup()
    assert _order(tree) == [f"one:{tree}", f"changed:{tree}"]


def test_each_worktree_is_set_up_for_itself(
    repo: _Repo, tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One tree's marker must not vouch for another tree of the same repo."""
    other = repo.worktree("agent-2")
    _configure(repo, _append("ran:"))

    _setup()
    monkeypatch.chdir(other)
    _setup()

    assert _order(tree) == [f"ran:{tree}"]
    assert _order(other) == [f"ran:{other}"]
    assert [e["worktree"] for e in _events() if e["outcome"] == "ready"] == [
        str(tree),
        str(other),
    ]


# --- failure ---------------------------------------------------------------


def test_nonzero_command_fails_without_printing_its_output(
    repo: _Repo, tree: Path
) -> None:
    _configure(
        repo,
        _py(f"print({_PRINTED!r}, flush=True); raise SystemExit(7)"),
        _append("never:"),
    )

    result = _setup()

    assert result.exit_code == _EXIT_FAILED
    printed = _printed(result)
    assert printed["state"] == "failed"
    assert "command 1/2" in str(printed["detail"])
    assert "exit 7" in str(printed["detail"])
    assert _order(tree) == []
    assert not (tree / ".cw" / "worktree-setup.done").exists()
    assert _outcomes() == ["started", "failed"]
    last = _events()[-1]
    assert last["exit_status"] == _EXIT_FAILED
    assert last["detail"] == printed["detail"]
    log = (tree / ".cw" / "worktree-setup.log").read_text(encoding="utf-8")
    assert _PRINTED in log
    assert _PRINTED not in result.output
    assert _PRINTED not in str(_events())


def test_missing_binary_fails(repo: _Repo, tree: Path, tmp_path: Path) -> None:
    _configure(repo, [str(tmp_path / "no-such-binary")])

    result = _setup()

    assert result.exit_code == _EXIT_FAILED
    assert "did not run" in str(_printed(result)["detail"])
    assert not (tree / ".cw" / "worktree-setup.done").exists()
    assert _outcomes() == ["started", "failed"]


def test_unknown_client_is_an_ordinary_error(repo: _Repo, tree: Path) -> None:
    _configure(repo, _append("one:"))

    result = _setup("nobody")

    assert result.exit_code == 1
    assert "nobody" in result.stderr
    assert result.stdout == ""
    assert _order(tree) == []
    assert _events() == []


# --- refusals --------------------------------------------------------------


def _assert_refused(result: Result, where: Path, reason: str) -> None:
    assert result.exit_code == _EXIT_REFUSED, result.output
    printed = _printed(result)
    assert printed["state"] == "refused"
    assert printed["recorded"] is True
    assert reason in str(printed["detail"])
    assert _order(where) == []
    assert not (where / ".cw").exists()
    (event,) = _events()
    assert event == {
        "client": "a",
        "worktree": str(where),
        "outcome": "failed",
        "exit_status": _EXIT_REFUSED,
        "detail": printed["detail"],
    }


def test_refuses_outside_a_git_worktree(
    repo: _Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    _configure(repo, _append("one:"))

    _assert_refused(_setup(), plain, "not in a git worktree")


def test_refuses_the_main_checkout(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo.root)
    _configure(repo, _append("one:"))

    _assert_refused(_setup(), repo.root, "main checkout")


@pytest.mark.parametrize("configured", ["subdirectory", "linked worktree"])
def test_refuses_the_main_checkout_whatever_the_configured_path(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    """The configured path need not be the main checkout for git to know it."""
    if configured == "subdirectory":
        path = repo.root / "sub"
        path.mkdir()
    else:
        path = repo.worktree("configured")
    monkeypatch.chdir(repo.root)
    write_clients_yaml(
        ClientSpec("a", path, extra={"worktree_setup": [_append("one:")]})
    )

    _assert_refused(_setup(), repo.root, "main checkout")


def test_refuses_a_linked_worktree_configured_as_the_checkout(
    repo: _Repo, tree: Path
) -> None:
    """The git dir says linked worktree; the configured path says hands off."""
    write_clients_yaml(
        ClientSpec("a", tree, extra={"worktree_setup": [_append("one:")]})
    )

    _assert_refused(_setup(), tree, "main checkout")


def test_refuses_when_the_git_dir_cannot_be_read(
    repo: _Repo, tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_git_dir(flag: str, cwd: Path) -> Path | None:
        return None if flag == "--git-dir" else _rev_parse_path(flag, cwd)

    monkeypatch.setattr("cw.cli.worktree._rev_parse_path", _no_git_dir)
    _configure(repo, _append("one:"))

    _assert_refused(_setup(), tree, "main checkout")


def test_refuses_the_shared_session_worktree(repo: _Repo, tree: Path) -> None:
    context = tree / ".claude" / "cw-context.json"
    context.parent.mkdir()
    context.write_text("{}", encoding="utf-8")
    _configure(repo, _append("one:"))

    _assert_refused(_setup(), tree, "cw-context.json")


def test_refuses_an_absolute_project_environment(
    repo: _Repo, tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "shared-venv"))
    _configure(repo, _append("one:"))

    _assert_refused(_setup(), tree, "UV_PROJECT_ENVIRONMENT")


def test_refuses_a_symlinked_venv(repo: _Repo, tree: Path, tmp_path: Path) -> None:
    # The target is absent on purpose: a dangling link is refused as well.
    (tree / ".venv").symlink_to(tmp_path / "shared-venv")
    _configure(repo, _append("one:"))

    _assert_refused(_setup(), tree, ".venv")


def test_refuses_when_the_client_repository_cannot_be_read(
    repo: _Repo, tree: Path, tmp_path: Path
) -> None:
    repo.commands = [_append("one:")]
    write_clients_yaml(
        ClientSpec("a", tmp_path / "gone", extra={"worktree_setup": [_append("one:")]})
    )

    _assert_refused(_setup(), tree, "does not belong to client a's repository")


def test_two_unresolvable_repositories_are_not_the_same_one(tmp_path: Path) -> None:
    client = ClientConfig(name="a", workspace_path=tmp_path / "gone")

    refusal = _setup_refusal(client, tmp_path)

    assert refusal is not None
    assert "does not belong to client a's repository" in refusal


def test_a_client_cannot_set_up_another_clients_worktree(
    repo: _Repo,
    tree: Path,
    make_git_repo: Callable[..., Path],
) -> None:
    other = _Repo("b", make_git_repo("repo-b"))
    repo.commands = [_append("a:")]
    other.commands = [_append("b:")]
    write_clients_yaml(repo.spec(), other.spec())

    refused = _setup("b")

    assert refused.exit_code == _EXIT_REFUSED
    assert "does not belong to client b's repository" in refused.stdout
    assert _order(tree) == []
    assert _setup("a").exit_code == 0
    assert _order(tree) == [f"a:{tree}"]


# --- the commands' environment ---------------------------------------------


def test_child_environment_drops_git_and_virtual_env(
    repo: _Repo, tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative UV_PROJECT_ENVIRONMENT stays inside the tree, so it is kept."""
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "caller-venv"))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "decoy"))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "local-venv")
    names = ("VIRTUAL_ENV", "GIT_DIR", "UV_PROJECT_ENVIRONMENT")
    _configure(repo, _py(f"import os; print([os.environ.get(n) for n in {names}])"))

    result = _setup()

    assert result.exit_code == 0
    log = (tree / ".cw" / "worktree-setup.log").read_text(encoding="utf-8")
    assert log == "[None, None, 'local-venv']\n"


# --- the record ------------------------------------------------------------


def _status() -> dict[str, object]:
    result = _setup("a", "--status")
    assert result.exit_code == 0, result.output
    return _printed(result)


def test_status_is_none_before_any_setup_and_runs_nothing(
    repo: _Repo, tree: Path
) -> None:
    _configure(repo, _append("one:"))

    assert _status() == {"state": "none", "exit_status": None, "detail": None}
    assert _order(tree) == []
    assert _events() == []


def test_status_reports_the_latest_outcome(repo: _Repo, tree: Path) -> None:
    _configure(repo, _py("raise SystemExit(7)"))
    failed = _printed(_setup())
    assert _status() == {
        "state": "failed",
        "exit_status": _EXIT_FAILED,
        "detail": failed["detail"],
    }

    _configure(repo, _append("one:"))
    _setup()
    assert _status() == {"state": "ready", "exit_status": 0, "detail": None}
    assert len(_order(tree)) == 1


@pytest.mark.usefixtures("tree")
def test_interrupted_setup_reads_started_even_after_an_older_failure(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo, _py("raise SystemExit(7)"))
    _setup()

    def _interrupted(*_args: object, **_kwargs: object) -> None:
        msg = "killed"
        raise RuntimeError(msg)

    monkeypatch.setattr(_RUNNER, _interrupted)
    assert isinstance(_setup().exception, RuntimeError)

    assert _status()["state"] == "started"


@pytest.mark.usefixtures("tree")
def test_status_is_per_worktree_and_per_client(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = repo.worktree("agent-2")
    twin = ClientSpec("twin", repo.root, extra={"worktree_setup": [["true"]]})
    repo.commands = [_py("raise SystemExit(7)")]
    write_clients_yaml(repo.spec(), twin)
    _setup()

    assert _printed(_setup("twin", "--status"))["state"] == "none"
    monkeypatch.chdir(other)
    assert _status()["state"] == "none"


def test_status_outside_git_reads_the_recorded_refusal(
    repo: _Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.chdir(plain)
    _configure(repo, _append("one:"))
    _setup()

    status = _status()

    assert (status["state"], status["exit_status"]) == ("failed", _EXIT_REFUSED)


@pytest.mark.parametrize(("code", "expected"), [(0, 0), (7, _EXIT_FAILED)])
def test_unwritable_record_keeps_the_exit_status(
    repo: _Repo,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: int,
    expected: int,
) -> None:
    def _denied(*_args: object, **_kwargs: object) -> None:
        raise PermissionError

    monkeypatch.setattr("cw.worktree_setup.record_event", _denied)
    _configure(repo, _append("one:"), _py(f"raise SystemExit({code})"))

    result = _setup()

    assert result.exit_code == expected
    assert _printed(result)["recorded"] is False
    assert len(_order(tree)) == 1
    assert "worktree.setup" in caplog.text


def test_record_outlives_the_worktree(
    repo: _Repo, tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(repo, [sys.executable, "-c", "raise SystemExit(7)"])
    _setup()
    monkeypatch.chdir(repo.root)
    shutil.rmtree(tree)

    last = _events()[-1]

    assert (last["worktree"], last["outcome"]) == (str(tree), "failed")
