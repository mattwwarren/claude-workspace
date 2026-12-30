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
from tests._tool_fakes import GhReply, StatefulGhCli

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest
    from click.testing import Result

CLIENT = "acme"
TICKET = "123"
BRANCH = f"dev/{TICKET}"
TRAILER = "Auto-Dev-Stage: impl-complete"
PR_NUMBER = 7
PR_URL = f"{StatefulGhCli.REPO_URL}/pull/{PR_NUMBER}"

# gh's own stderr for a PR head with no check at all, as in tests/test_gh.py.
NO_CHECKS = GhReply(1, "", f"no checks reported on the '{BRANCH}' branch\n")
UNREADABLE_CHECKS = GhReply(1, "", "HTTP 502")
# The first three required checks of the captured green list, in order.
MACOS, UBUNTU, CHANGELOG = (
    "test (macos-latest, 3.13)",
    "test (ubuntu-latest, 3.13)",
    "gate-changelog",
)
_STATES = {
    "pass": "SUCCESS",
    "fail": "FAILURE",
    "pending": "IN_PROGRESS",
    "cancel": "CANCELLED",
    "skipping": "SKIPPED",
}


def checks_payload(*buckets: str) -> GhReply:
    """The captured green list with its checks put in *buckets*, in order."""
    rows = json.loads(StatefulGhCli.GREEN_CHECKS.read_text(encoding="utf-8"))
    for row, bucket in zip(rows, buckets, strict=True):
        row.update(bucket=bucket, state=_STATES[bucket])
    code = 8 if "pending" in buckets else int(bool({"fail", "cancel"} & set(buckets)))
    return GhReply(code, json.dumps(rows), "")


#: Every way required checks can be not green: the reply, and each sentence.
NOT_GREEN = [
    (
        checks_payload("pass", "pending", "pending"),
        [f"required checks are still pending on {PR_URL}: {UBUNTU}, {CHANGELOG}"],
    ),
    (
        checks_payload("cancel", "pass", "pass"),
        [f"required checks were cancelled on {PR_URL}: {MACOS}"],
    ),
    (
        GhReply(
            0,
            StatefulGhCli.GREEN_CHECKS.with_name(
                "gh_pr_checks_required_2777_failing.json"
            ).read_text(encoding="utf-8"),
            "",
        ),
        [f"required checks are failing on {PR_URL}: {MACOS}"],
    ),
    (
        checks_payload("pending", "cancel", "fail"),
        [
            f"required checks are failing on {PR_URL}: {CHANGELOG}",
            f"required checks were cancelled on {PR_URL}: {UBUNTU}",
            f"required checks are still pending on {PR_URL}: {MACOS}",
        ],
    ),
]
NOT_GREEN_IDS = ["pending", "cancelled", "failing", "mixed"]


def error_text(result: Result) -> str:
    """The message of a command that exited 1 through ``handle_errors``."""
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    return result.stderr.removeprefix("Error: ").rstrip("\n")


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

    def throwaway_worktree(
        self, monkeypatch: pytest.MonkeyPatch, *, keep_branch: bool = False
    ) -> None:
        """Swap the ticket worktree for one on ``worktree-x``, as a harness makes.

        The ticket branch is deleted unless *keep_branch*. The run's ``worktree``
        becomes the new directory and the process moves into it.
        """
        monkeypatch.chdir(self.repo)
        git_in(self.repo, "worktree", "remove", "--force", str(self.worktree))
        if not keep_branch:
            git_in(self.repo, "branch", "-D", BRANCH)
        self.worktree = self.worktree.with_name("harness-wt")
        git_in(
            self.repo, "worktree", "add", "-b", "worktree-x", str(self.worktree), "main"
        )
        monkeypatch.chdir(self.worktree)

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

    def through_finalize(self) -> str:
        """An open, unarmed, green PR at the reviewed tip, recorded; its URL."""
        self.through_review()
        url = self.gh.add_pr(PR_NUMBER, BRANCH, self.head())
        self.ok("record", "--phase", "finalize")
        return url

    def through_local_review(self) -> None:
        self.through_review()
        self.ok("record", "--phase", "intake", "--result", "local")

    def state(self) -> dict[str, Any]:
        """``.cw/guided-state.json`` as saved."""
        path = self.worktree / ".cw" / "guided-state.json"
        state: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return state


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
