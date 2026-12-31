"""The ``cw review confirm`` / ``delta-confirm`` test harness (#2787, #2980).

Hoisted from ``tests/test_cli_review_confirm.py`` so the resolution round's
CLI tests (``tests/test_cli_review_converge_delta.py``) drive the same seams: a
pushed feature worktree, its dev-queue row, the codex ``RealCodexRunner`` /
Claude ``RealClaudeRunner`` replaced by scripted fakes, and spies that wrap the
real ``run_review`` / ``run_claude_review``. ``Harness.argv`` names the
command, so ``args()`` builds either command's argv.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from click.testing import CliRunner

from cw import claude_review, codex_review
from cw.claude_review import FakeClaudeRunner
from cw.cli import main
from cw.codex_review import _prepare_review_pass
from cw.config import get_client
from cw.dev_queue import add_ticket
from cw.models import LaneConfig, QueueItemStatus, Stage
from cw.ticket_snapshot import SnapshotContext
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._codex_review_helpers import _SequencedRunner, exclude_cw_dir
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.git_repos import git_in
from tests._shared.session_round import SessionClaudeRunner, is_session_turn
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.ticket_context import observed_issue_envelope
from tests._tool_fakes import ScriptedCodexRunner

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    import pytest
    from click.testing import Result

    from cw.claude_review import ClaudeRunResult
    from cw.codex_runner import CodexRunResult
    from cw.models import TicketTask
    from tests._tool_fakes import CodexReply

#: ``cw review confirm``'s argv prefix, the default command.
CONFIRM_ARGV = ("review", "confirm")


@dataclass
class Harness:
    """A pushed feature worktree, its dev-queue row and the injected runner seam."""

    repo: Path
    task: TicketTask
    roles: list[str]
    cli: CliRunner
    monkeypatch: pytest.MonkeyPatch
    ticket: str
    client: str
    argv: tuple[str, ...] = CONFIRM_ARGV

    def results(
        self, *first: CodexRunResult, rest: CodexRunResult
    ) -> list[CodexRunResult]:
        """One result per role: *first* in role order, then *rest* for the others."""
        return [*first, *([rest] * (len(self.roles) - len(first)))]

    def all_roles(self, result: CodexRunResult) -> list[CodexRunResult]:
        return [result] * len(self.roles)

    def args(self, *extra: str) -> list[str]:
        return [
            *self.argv,
            "--ticket-id",
            self.ticket,
            "-c",
            self.client,
            "--worktree",
            str(self.repo),
            *extra,
        ]

    def invoke(
        self, results: Sequence[CodexRunResult], *extra: str
    ) -> tuple[Result, _SequencedRunner]:
        """Run the command against a ``_SequencedRunner`` queued with *results*."""
        runner = _SequencedRunner(list(results))
        self.monkeypatch.setattr("cw.codex_runner.RealCodexRunner", lambda: runner)
        return self.cli.invoke(main, self.args(*extra)), runner

    def invoke_session(
        self, reply: CodexReply, *extra: str
    ) -> tuple[Result, ScriptedCodexRunner]:
        """Run the command with *reply* answering each session turn (#4702)."""
        runner = ScriptedCodexRunner().add(is_session_turn, reply)
        self.monkeypatch.setattr("cw.codex_runner.RealCodexRunner", lambda: runner)
        return self.cli.invoke(main, self.args(*extra)), runner

    def _recording[**P, R](
        self,
        real: Callable[P, R],
        calls: list[dict[str, object]],
        after: Callable[[Path], None] | None,
    ) -> Callable[P, R]:
        """*real*, recording each call's keyword arguments, then running *after*."""

        def _spy(*args: P.args, **kwargs: P.kwargs) -> R:
            calls.append(dict(kwargs))
            outcome = real(*args, **kwargs)
            if after is not None:
                after(self.repo)
            return outcome

        return _spy

    def spy_run_review(
        self, *, after: Callable[[Path], None] | None = None
    ) -> list[dict[str, object]]:
        """Wrap the real ``run_review``, recording each call's keyword arguments."""
        calls: list[dict[str, object]] = []
        spy = self._recording(codex_review.run_review, calls, after)
        self.monkeypatch.setattr("cw.codex_review.run_review", spy)
        return calls

    def head(self) -> str:
        return git_in(self.repo, "rev-parse", "HEAD")

    def patch_claude(self, results: Sequence[ClaudeRunResult]) -> FakeClaudeRunner:
        """Install a ``FakeClaudeRunner`` and a deterministic ``claude`` binary.

        ``claude`` is not in the optional-binary denylist, so the binary check
        is the ``_which_claude`` seam, patched to a deterministic path.
        """
        runner = FakeClaudeRunner(results=list(results))
        self.monkeypatch.setattr("cw.claude_review.RealClaudeRunner", lambda: runner)
        self.monkeypatch.setattr(
            "cw.claude_review._which_claude", lambda: "/usr/bin/claude"
        )
        return runner

    def patch_session_claude(self, runner: SessionClaudeRunner) -> None:
        """Install *runner* as the one-session Claude backend (#4702)."""
        self.monkeypatch.setattr("cw.claude_review.RealClaudeRunner", lambda: runner)
        self.monkeypatch.setattr(
            "cw.claude_review._which_claude", lambda: "/usr/bin/claude"
        )

    def invoke_claude(
        self, results: Sequence[ClaudeRunResult], *extra: str
    ) -> tuple[Result, FakeClaudeRunner]:
        """Run ``confirm --backend claude`` against a ``FakeClaudeRunner`` (#2791)."""
        runner = self.patch_claude(results)
        return self.cli.invoke(main, self.args("--backend", "claude", *extra)), runner

    def spy_claude_review(
        self, *, after: Callable[[Path], None] | None = None
    ) -> list[dict[str, object]]:
        """Wrap the real ``run_claude_review``, recording each call's kwargs."""
        calls: list[dict[str, object]] = []
        spy = self._recording(claude_review.run_claude_review, calls, after)
        self.monkeypatch.setattr("cw.claude_review.run_claude_review", spy)
        return calls


def make_harness(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    monkeypatch: pytest.MonkeyPatch,
    *,
    ticket: str,
    client: str,
    session: str,
    argv: tuple[str, ...] = CONFIRM_ARGV,
    client_extra: Mapping[str, object] | None = None,
    per_role: bool = False,
) -> Harness:
    """A :class:`Harness` over a fresh pushed feature worktree.

    Writes the client (*client_extra* rides in its ``clients.yaml`` entry,
    e.g. a ``review`` block), adds the RUNNING REVIEW-stage dev-queue row,
    and reads the reviewer roster the pass selects. *per_role* sets the lane's
    ``codex_review_per_role`` key; without it a round is one session (#4702).
    """
    repo, _origin = make_git_repo_with_origin("wt-confirm")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    write_clients_yaml(
        ClientSpec(
            client,
            workspace_path=workspace,
            lanes=[LaneConfig(name="default", codex_review_per_role=True)]
            if per_role
            else (),
            extra=dict(client_extra or {}),
        )
    )
    task = _make_ticket_task(
        ticket_id=ticket,
        client=client,
        stage=Stage.REVIEW,
        status=QueueItemStatus.RUNNING,
        session_id=session,
        worktree_path=repo,
        scope_hint="small",
    )
    add_ticket(task)
    roles = _prepare_review_pass(
        task,
        repo,
        "main",
        config_branch="main",
    ).roles
    return Harness(
        repo=repo,
        task=task,
        roles=list(roles),
        cli=CliRunner(),
        monkeypatch=monkeypatch,
        ticket=ticket,
        client=client,
        argv=argv,
    )


def round_snapshots(call: Mapping[str, object]) -> SnapshotContext:
    """The snapshot context a recorded review call received."""
    snapshots = call["snapshots"]
    assert isinstance(snapshots, SnapshotContext)
    return snapshots


def tolerate_paths(harness: Harness, *paths: str) -> None:
    """Rewrite the harness client's entry with ``review.tolerated_worktree_paths``.

    The client's other explicitly-set fields (including any ``review`` keys the
    harness was built with) are kept; only the tolerated list is replaced (#3693).
    """
    client = get_client(harness.client)
    write_clients_yaml(
        ClientSpec.from_config(
            client, extra={"review": {"tolerated_worktree_paths": list(paths)}}
        )
    )


def github_tracked(harness: Harness) -> list[str]:
    """Track the harness client on ``github-issues`` and stub the snapshot fetch.

    The stub answers with the observed issue envelope, so a refresh never
    launches ``gh``. Returns the ticket ids it was asked for, one per refresh.
    A refresh rewrites ``.cw/context.json``, so the worktree git-excludes
    ``.cw/`` as a real cw worktree does.
    """
    exclude_cw_dir(harness.repo)
    _write_tracker_config(get_client(harness.client).workspace_path, "github-issues")
    asked: list[str] = []

    def _fetch(ticket_id: str, _timeout: int, **_kwargs: object) -> dict[str, object]:
        asked.append(ticket_id)
        return observed_issue_envelope()

    harness.monkeypatch.setattr(
        "cw.ticket_snapshot._fetch.fetch_issue_snapshot", _fetch
    )
    return asked
