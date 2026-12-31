"""The codex lane's clean-mode Claude confirm as one session (#4702).

The gate and its ledger rules are ``tests/test_codex_clean_confirm.py``'s; these
tests pin only what a one-session confirm changes about them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.claude_review import ClaudeRunResult
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import SessionRound
from tests._codex_review_helpers import _finding_payload, _task, exclude_cw_dir
from tests._review_convergence_helpers import write_ledger
from tests._shared.clean_confirm_gate import (
    _apply,
    _awaiting_at,
    _client,
    _head,
    _ledger,
    _resume,
    confirm_repo,
    patch_confirm_claude_on_path,
)
from tests._shared.session_round import SessionClaudeRunner, session_doc

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.auto_dev_result import Blocker
    from cw.codex_clean_confirm import CleanConfirmOutcome

_CODE = "Code Quality Reviewer"


@pytest.fixture(autouse=True)
def _claude_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_confirm_claude_on_path(monkeypatch)


@pytest.fixture
def wt(make_git_repo_with_origin: Callable[..., tuple[Path, Path]]) -> Path:
    path = confirm_repo(make_git_repo_with_origin)
    exclude_cw_dir(path)
    return path


def _spec(wt: Path) -> SessionRound:
    return SessionRound(_client(wt), _task(), TurnLog())


def _via(
    path: str, wt: Path, runner: SessionClaudeRunner, spec: SessionRound
) -> CleanConfirmOutcome:
    """Reach the confirm after a clean codex loop, or by resuming one."""
    if path == "loop":
        return _apply(wt, _client(wt), runner, session_round=spec)
    write_ledger(wt, _awaiting_at(wt, _head(wt)))
    outcome = _resume(wt, _client(wt), runner, session_round=spec)
    assert outcome is not None
    return outcome


def _blocker(outcome: CleanConfirmOutcome) -> Blocker:
    blocker = outcome.result.blocker
    assert blocker is not None
    return blocker


_must_fix = {
    _CODE: session_doc(
        _CODE,
        _finding_payload(
            severity="MUST_FIX",
            file="feature.py",
            line_start=1,
            line_end=1,
            evidence="x = 1",
        ),
    )
}

both_paths = pytest.mark.parametrize("path", ["loop", "resume"])


@both_paths
def test_one_call_and_a_clean_round_converges(wt: Path, path: str) -> None:
    runner = SessionClaudeRunner()

    outcome = _via(path, wt, runner, _spec(wt))

    assert len(runner.stdins) == 1
    assert outcome.result.blocker is None
    ledger = _ledger(wt)
    assert ledger.status == "converged"
    assert [r.kind for r in ledger.rounds] == ["loop", "confirm"]
    assert _CODE in ledger.rounds[-1].roster


@both_paths
def test_a_must_fix_is_recorded_and_parks(wt: Path, path: str) -> None:
    outcome = _via(path, wt, SessionClaudeRunner(_must_fix), _spec(wt))

    assert _blocker(outcome).reason == "codex_must_fix_findings"
    ledger = _ledger(wt)
    assert ledger.rounds[-1].kind == "confirm"
    assert ledger.rounds[-1].clean is False


@both_paths
def test_an_unreadable_ticket_records_nothing(wt: Path, path: str) -> None:
    runner = SessionClaudeRunner(_must_fix, ticket_read_error="linear get_issue: 401")

    outcome = _via(path, wt, runner, _spec(wt))

    blocker = _blocker(outcome)
    assert blocker.reason == "plan_missing_context"
    assert blocker.retry_eligible is False
    assert "linear get_issue: 401" in blocker.details
    assert "codex_review_per_role: true" in blocker.details
    assert "network access" in blocker.details
    ledger = _ledger(wt)
    assert ledger.status == "awaiting_confirm"
    assert [r.kind for r in ledger.rounds] == ["loop"]
    assert ledger.confirm_failures == []


def test_a_failed_turn_counts_a_confirm_failure(wt: Path) -> None:
    runner = SessionClaudeRunner(raw_result=ClaudeRunResult(1, "", "boom"))

    outcome = _via("loop", wt, runner, _spec(wt))

    assert _blocker(outcome).reason == "confirm_backend_unavailable"
    ledger = _ledger(wt)
    assert ledger.status == "awaiting_confirm"
    assert len(ledger.confirm_failures) == 1


def test_a_timeout_is_not_an_outage_and_names_no_ticket_hint(wt: Path) -> None:
    runner = SessionClaudeRunner(raw_result=ClaudeRunResult(-1, "", "", timed_out=True))

    outcome = _via("loop", wt, runner, _spec(wt))

    assert _blocker(outcome).reason == "codex_review_unparseable"
    assert "codex_timeout" in _blocker(outcome).details
    assert "codex_review_per_role" not in _blocker(outcome).details
    assert _ledger(wt).confirm_failures == []


def test_ids_accumulate_on_the_runs_own_log(wt: Path) -> None:
    spec = _spec(wt)
    spec.posts.add(["IC_loop"])

    _via("loop", wt, SessionClaudeRunner(posted=("IC_confirm",)), spec)

    assert spec.posts.ids == ["IC_loop", "IC_confirm"]


def test_an_earlier_loop_round_error_does_not_stop_the_confirm(wt: Path) -> None:
    spec = _spec(wt)
    spec.ticket_errors.append("the review session could not read the ticket: old")

    outcome = _via("loop", wt, SessionClaudeRunner(), spec)

    assert outcome.result.blocker is None
    assert _ledger(wt).status == "converged"
