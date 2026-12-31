"""Drivers of the codex lane's clean-mode confirm gate (#2791, #4702).

Plain functions, no fixtures, shared by the per-role tests
(``tests/test_codex_clean_confirm.py``) and the one-session tests
(``tests/test_codex_clean_confirm_session.py``). Each of those modules declares
its own ``wt`` and autouse fixture over :func:`confirm_repo` and
:func:`patch_confirm_claude_on_path`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.codex_clean_confirm import apply_clean_confirm, resume_pending_confirm
from cw.codex_review import synthesize_codex_review_result
from cw.models import ClientConfig
from cw.models.client import ReviewConfig
from cw.review_convergence import LEDGER_RELATIVE_PATH, load_ledger
from cw.ticket_snapshot import DEFAULT_SNAPSHOT_CONTEXT, SnapshotContext
from tests._codex_review_helpers import _task
from tests._review_convergence_helpers import fresh_ledger, live_merge_base, record
from tests._shared.git_repos import git_in
from tests._shared.review_builders import _make_diff, _make_reviewer_doc

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    import pytest

    from cw.auto_dev_result import AutoDevResult
    from cw.claude_review import ClaudeRunner
    from cw.codex_clean_confirm import CleanConfirmOutcome
    from cw.codex_review import SessionRound
    from cw.review_convergence import ConfirmBackend, ConvergenceLedger, RoundFinding
    from cw.review_findings import ReviewVerdict


def patch_confirm_claude_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the gate's ``claude`` lookup succeed without a real binary."""
    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")


def confirm_repo(make_git_repo_with_origin: Callable[..., tuple[Path, Path]]) -> Path:
    """A feature worktree pushed to a bare origin."""
    worktree, _origin = make_git_repo_with_origin("clean-confirm")
    return worktree


def _head(wt: Path) -> str:
    return git_in(wt, "rev-parse", "HEAD")


def _client(
    wt: Path,
    *,
    convergence: str = "clean",
    confirm: ConfirmBackend | None = None,
    max_cycles: int | None = None,
    default_branch: str = "main",
    tolerated: tuple[str, ...] = (),
) -> ClientConfig:
    return ClientConfig(
        name="test",
        workspace_path=wt,
        default_branch=default_branch,
        review=ReviewConfig.model_validate(
            {
                "convergence": convergence,
                "confirm_backend": confirm,
                "max_cycles": max_cycles,
                "tolerated_worktree_paths": list(tolerated),
            }
        ),
    )


def _codex(wt: Path, *, sha: str | None = None) -> tuple[AutoDevResult, ReviewVerdict]:
    """A clean codex result and verdict at HEAD, as the fix loop returns them."""
    result, verdict = synthesize_codex_review_result(
        task=_task(),
        worktree=wt,
        documents=[_make_reviewer_doc(reviewer_role="Code Quality Reviewer")],
        failures=[],
        diff=_make_diff("x = 1", files={"feature.py": [1]}),
        reviewed_sha=sha or _head(wt),
        session_id="s-codex",
        default_branch="main",
        fix_loop_enabled=True,
    )
    assert result.blocker is None
    assert verdict is not None
    return result, verdict


def _apply(
    wt: Path,
    client: ClientConfig,
    runner: ClaudeRunner,
    *,
    codex: tuple[AutoDevResult, ReviewVerdict | None] | None = None,
    deadline: float | None = None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
    session_round: SessionRound | None = None,
) -> CleanConfirmOutcome:
    result, verdict = codex if codex is not None else _codex(wt)
    return apply_clean_confirm(
        task=_task(),
        worktree=wt,
        client=client,
        sid="sid-1",
        runner=runner,
        deadline=deadline,
        result=result,
        verdict=verdict,
        snapshots=snapshots,
        session_round=session_round,
    )


def _resume(
    wt: Path,
    client: ClientConfig,
    runner: ClaudeRunner,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
    session_round: SessionRound | None = None,
) -> CleanConfirmOutcome | None:
    return resume_pending_confirm(
        task=_task(),
        worktree=wt,
        client=client,
        sid="sid-1",
        runner=runner,
        deadline=None,
        snapshots=snapshots,
        session_round=session_round,
    )


def _ledger(wt: Path) -> ConvergenceLedger:
    ledger = load_ledger(wt / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    return ledger


def _codex_ledger(
    wt: Path, *rounds: tuple[str, list[RoundFinding]], max_cycles: int = 8
) -> ConvergenceLedger:
    """A codex-lane ledger for this ticket and fork point, via the real engine."""
    ledger = fresh_ledger(
        confirm=None,
        loop_backend="codex",
        fork_point=live_merge_base(wt),
        max_cycles=max_cycles,
    )
    for sha, findings in rounds:
        ledger, _ = record(ledger, *findings, sha=sha, backend="codex")
    return ledger


def _awaiting_at(wt: Path, sha: str) -> ConvergenceLedger:
    ledger = _codex_ledger(wt, (sha, []))
    assert ledger.status == "awaiting_confirm"
    return ledger
