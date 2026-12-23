"""A guided run in a sandbox: a client repo, its ticket worktree and a fake ``gh``.

Shared by the ``cw guided`` tests. Every command runs in process.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from click.testing import CliRunner

from cw.cli import main
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.git_repos import add_bare_origin, git_in
from tests._tool_fakes import StatefulGhCli

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest
    from click.testing import Result

CLIENT = "acme"
TICKET = "123"
BRANCH = f"dev/{TICKET}"
TRAILER = "Auto-Dev-Stage: impl-complete"


@dataclass
class GuidedRun:
    """A client repository, its ticket worktree and the fake ``gh``."""

    repo: Path
    worktree: Path
    gh: StatefulGhCli

    def invoke(self, *args: str) -> Result:
        """``cw guided <verb> 123 -c acme <rest>`` in process."""
        verb, *rest = args
        return CliRunner().invoke(main, ["guided", verb, TICKET, "-c", CLIENT, *rest])

    def ok(self, *args: str) -> dict[str, Any]:
        result = self.invoke(*args)
        assert result.exit_code == 0, result.output
        payload: dict[str, Any] = json.loads(result.stdout)
        return payload

    def status(self) -> dict[str, Any]:
        return self.ok("status")

    def commit(self, message: str = "work") -> str:
        git_in(self.worktree, "commit", "--allow-empty", "-m", message)
        return self.head()

    def head(self) -> str:
        return git_in(self.worktree, "rev-parse", "HEAD")

    def origin_tip(self) -> str:
        """The branch tip in the bare origin itself, or ``""``."""
        out = git_in(self.repo, "ls-remote", "origin", f"refs/heads/{BRANCH}")
        return out.split()[0] if out else ""

    def write_cw(self, name: str, text: str = "x\n") -> Path:
        path = self.worktree / ".cw" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def through_plan(self) -> None:
        self.ok("record", "--phase", "intake", "--result", "pr")
        self.write_cw("plan.md")
        self.ok("record", "--phase", "plan")

    def through_implement(self) -> None:
        self.through_plan()
        self.commit(f"feat: x\n\n{TRAILER}")
        self.ok("push")
        self.ok("record", "--phase", "implement")

    def through_review(self) -> None:
        self.through_implement()
        self.ok("record", "--phase", "review")


def build_guided_run(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> GuidedRun:
    """The client repo, its bare origin and a linked worktree on the branch."""
    repo = make_git_repo("ws")
    add_bare_origin(repo)
    git_in(repo, "remote", "set-head", "origin", "main")
    worktree = tmp_path / "ticket-wt"
    git_in(repo, "worktree", "add", "-b", BRANCH, str(worktree))
    write_clients_yaml(ClientSpec(CLIENT, workspace_path=repo))
    monkeypatch.chdir(worktree)
    gh = StatefulGhCli()
    gh.install(monkeypatch)
    return GuidedRun(repo, worktree, gh)
