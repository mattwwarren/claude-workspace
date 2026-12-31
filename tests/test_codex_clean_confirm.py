"""Tests for ``cw.codex_clean_confirm``: the codex-lane clean-mode gate (#2791).

A real feature branch pushed to a bare origin, a real ledger on disk driven
through the real engine, the real Claude review pass, and a fake ``claude -p``
answering each reviewer role with an envelope from
``tests/_claude_review_helpers``. ``_which_claude`` is patched for every test,
so no real ``claude`` binary is ever reached.
"""

from __future__ import annotations

import logging
import time
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw import codex_clean_confirm
from cw.auto_dev_result import (
    KNOWN_BLOCKER_REASONS,
    REVIEW_CONFIRM_MUST_FIX_BLOCKER_REASON,
    AutoDevResult,
)
from cw.claude_review import (
    CLAUDE_BACKEND_DETAILS_PREFIX,
    ClaudeReviewRound,
    ClaudeRunResult,
)
from cw.claude_review import core as claude_review_core
from cw.codex_clean_confirm import (
    CONFIRM_DEFER_RATIONALE,
    CleanConfirmOutcome,
    apply_clean_confirm,
    resume_pending_confirm,
    stop_details,
)
from cw.codex_clean_ledger import LOOP_DEFER_RATIONALE
from cw.codex_confirm_feedback import reenter_feedback
from cw.codex_review import (
    CODEX_CONVERGENCE_LEDGER_ERROR,
    CODEX_MUST_FIX_FINDINGS,
    CODEX_REVIEW_PARTIAL,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_REVIEW_WORKTREE_MUTATED,
    CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS,
    CODEX_REVIEWER_LABEL,
    make_codex_blocked,
    synthesize_codex_review_result,
)
from cw.dev_queue.storage import load_dev_queue
from cw.dispatch_state import load_executor_blocked_markers
from cw.events import read_events
from cw.models import ClientConfig, OrchestratorEventType, QueueItemStatus
from cw.models.client import ReviewConfig
from cw.review_convergence import (
    CONFIRM_ENGINE_DEFER_RATIONALE,
    CONFIRM_ENGINE_PARK_RATIONALE,
    LEDGER_RELATIVE_PATH,
    ConvergenceLedger,
    SettleTarget,
    converged_across_tolerated_merge,
    decided_finding,
    frozen_counts_from_verdict,
    load_bound_round_verdict,
    load_ledger,
    load_round_verdict,
    one_line,
    operator_settle,
    outstanding_held,
    round_verdict_path,
    stop_summary,
    tolerance_for_client,
)
from cw.review_engine.constants import ENGINE_ROLE
from cw.review_findings import has_held_findings
from cw.ticket_snapshot import DEFAULT_SNAPSHOT_CONTEXT, SnapshotContext
from tests._claude_review_helpers import (
    RoleAwareClaudeRunner,
    error_envelope,
    review_envelope,
)
from tests._cli_review_helpers import _seed_review_row
from tests._codex_review_helpers import _doc_json, _finding_payload, _task
from tests._review_convergence_helpers import (
    GAP_RATIONALE,
    GAP_SUMMARY,
    MAIN_ONLY_FILE,
    NOW,
    branch_that_merged_main,
    consolidated_verdict,
    fresh_ledger,
    gap_identity,
    held_gap,
    live_merge_base,
    merge_origin_commit,
    operator_finding,
    record,
    round_finding,
    stamp_dispositions,
    stopped_ledger,
    structurally_invalid_doc_json,
    write_ledger,
)
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.review_builders import (
    _EVIDENCE_GAP,
    _make_diff,
    _make_finding,
    _make_reviewer_doc,
)
from tests.test_review_convergence import _sharded

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.auto_dev_result import Blocker
    from cw.codex_clean_confirm import _Gate
    from cw.models import OrchestratorEvent
    from cw.review_convergence import ConfirmBackend, RoundFinding
    from cw.review_findings import Finding, ReviewVerdict

_MUST_FIX_SUMMARY = "feature constant is wrong"
_SHOULD_FIX_SUMMARY = "feature constant needs a name"


@pytest.fixture(autouse=True)
def _claude_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")


@pytest.fixture
def wt(make_git_repo_with_origin: Callable[..., tuple[Path, Path]]) -> Path:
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


def _clean_role(role: str) -> ClaudeRunResult:
    return ClaudeRunResult(0, review_envelope(_doc_json(role=role)), "")


def _finding(severity: str, summary: str) -> dict[str, object]:
    return _finding_payload(
        severity=severity,
        file="feature.py",
        line_start=1,
        line_end=1,
        summary=summary,
        evidence="x = 1",
    )


def _must_fix_role(role: str) -> ClaudeRunResult:
    findings = [
        _finding("MUST_FIX", _MUST_FIX_SUMMARY),
        _finding("SHOULD_FIX", _SHOULD_FIX_SUMMARY),
    ]
    return ClaudeRunResult(
        0, review_envelope(_doc_json(role=role, findings=findings)), ""
    )


def _only_role(severity: str, summary: str) -> Callable[[str], ClaudeRunResult]:
    """A reviewer responder whose only finding has *severity* (below MUST_FIX)."""

    def _respond(role: str) -> ClaudeRunResult:
        findings = [_finding(severity, summary)]
        return ClaudeRunResult(
            0, review_envelope(_doc_json(role=role, findings=findings)), ""
        )

    return _respond


def _assert_converged_on_sub_must_fix(
    outcome: CleanConfirmOutcome, wt: Path, severity: str
) -> None:
    assert outcome.result.blocker is None
    assert outcome.result.review.converged is True
    ledger = _ledger(wt)
    assert ledger.status == "converged"
    confirm = ledger.rounds[-1]
    assert confirm.kind == "confirm"
    assert confirm.clean is True
    if severity == "SHOULD_FIX":
        assert [e.outcome for e in ledger.settled] == ["defer"]
        assert ledger.settled[0].identity.severity == "SHOULD_FIX"
    else:
        assert ledger.settled == []


def _error_role(_role: str) -> ClaudeRunResult:
    return ClaudeRunResult(0, error_envelope(), "")


def _timeout_role(_role: str) -> ClaudeRunResult:
    return ClaudeRunResult(-1, "", "", timed_out=True)


def _discarding_role(_role: str) -> ClaudeRunResult:
    return ClaudeRunResult(
        0, review_envelope(structurally_invalid_doc_json("MUST_FIX")), ""
    )


def _apply(
    wt: Path,
    client: ClientConfig,
    runner: RoleAwareClaudeRunner,
    *,
    codex: tuple[AutoDevResult, ReviewVerdict | None] | None = None,
    deadline: float | None = None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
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
    )


def _resume(
    wt: Path,
    client: ClientConfig,
    runner: RoleAwareClaudeRunner,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
) -> CleanConfirmOutcome | None:
    return resume_pending_confirm(
        task=_task(),
        worktree=wt,
        client=client,
        sid="sid-1",
        runner=runner,
        deadline=None,
        snapshots=snapshots,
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


def _awaiting_at_head_with(
    wt: Path,
    *,
    loop_backend: str = "codex",
    ticket_id: str = "T-1",
    fork_point: str | None = None,
) -> ConvergenceLedger:
    """An ``awaiting_confirm``-at-HEAD ledger with one identity field changed.

    The confirm choice is an explicit independent ``claude``, which is what the
    client resolves to on a codex lane, so a changed choice cannot be what
    makes the resume decline: only the identity field under test can.
    """
    ledger = fresh_ledger(
        confirm="claude",
        loop_backend=loop_backend,
        ticket_id=ticket_id,
        fork_point=fork_point or live_merge_base(wt),
    )
    ledger, report = record(ledger, sha=_head(wt), backend=loop_backend)
    assert report.decision == "confirm_required"
    assert ledger.awaiting_confirm_sha == _head(wt)
    return ledger


def _converged_at(wt: Path, sha: str) -> ConvergenceLedger:
    ledger, report = record(_awaiting_at(wt, sha), sha=sha, kind="confirm")
    assert report.decision == "clean"
    return ledger


def _assert_unchanged(
    outcome: CleanConfirmOutcome, result: AutoDevResult, verdict: object
) -> None:
    assert outcome.result is result
    assert outcome.verdict is verdict
    assert outcome.reviewer_label == CODEX_REVIEWER_LABEL


# ---------------------------------------------------------------------------
# Skip branches: blocking mode never reads or writes a ledger
# ---------------------------------------------------------------------------


class TestSkipBranches:
    def test_a_blocking_client_is_untouched(self, wt: Path) -> None:
        codex = _codex(wt)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt, convergence="blocking"), runner, codex=codex)
        _assert_unchanged(outcome, *codex)
        assert not (wt / LEDGER_RELATIVE_PATH).exists()
        assert runner.roles == []

    def test_a_blocked_result_is_untouched(self, wt: Path) -> None:
        result, verdict = _codex(wt)
        blocked = result.model_copy(
            update={"status": "blocked", "blocker": _blocker(wt)}
        )
        outcome = _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_clean_role),
            codex=(blocked, verdict),
        )
        _assert_unchanged(outcome, blocked, verdict)
        assert not (wt / LEDGER_RELATIVE_PATH).exists()

    def test_a_missing_verdict_is_untouched(self, wt: Path) -> None:
        result, _ = _codex(wt)
        outcome = _apply(
            wt, _client(wt), RoleAwareClaudeRunner(_clean_role), codex=(result, None)
        )
        _assert_unchanged(outcome, result, None)
        assert not (wt / LEDGER_RELATIVE_PATH).exists()

    def test_resume_is_none_for_a_blocking_client(self, wt: Path) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        runner = RoleAwareClaudeRunner(_clean_role)
        assert _resume(wt, _client(wt, convergence="blocking"), runner) is None
        assert runner.roles == []


def _blocker(wt: Path) -> Blocker:
    blocker = make_codex_blocked(
        ticket_id="T-1", worktree=wt, reason=CODEX_MUST_FIX_FINDINGS
    ).blocker
    assert blocker is not None
    return blocker


# ---------------------------------------------------------------------------
# Convergence
# ---------------------------------------------------------------------------


class TestConverge:
    @pytest.mark.parametrize("severity", ["SHOULD_FIX", "NIT"])
    def test_a_confirm_with_only_sub_must_fix_findings_converges(
        self, wt: Path, severity: str
    ) -> None:
        runner = RoleAwareClaudeRunner(_only_role(severity, _SHOULD_FIX_SUMMARY))
        outcome = _apply(wt, _client(wt), runner)
        assert runner.roles
        _assert_converged_on_sub_must_fix(outcome, wt, severity)

    def test_confirm_keeps_an_explicit_should_fix_action_blocking(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = codex_clean_confirm.run_claude_review

        def _explicit(**kwargs: Any) -> ClaudeReviewRound:
            round_ = real(**kwargs)
            verdict = round_.verdict
            assert verdict is not None
            accepted = [
                item.model_copy(update={"adjudicated_fix": True})
                for item in verdict.accepted
            ]
            return round_._replace(
                verdict=verdict.model_copy(update={"accepted": accepted})
            )

        monkeypatch.setattr("cw.codex_clean_confirm.run_claude_review", _explicit)
        outcome = _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_only_role("SHOULD_FIX", "blocking requirement")),
        )

        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == CODEX_MUST_FIX_FINDINGS
        ledger = _ledger(wt)
        assert ledger.status == "in_progress"
        assert ledger.rounds[-1].kind == "confirm"
        assert ledger.rounds[-1].new_fix == 1
        assert ledger.settled == []

    def test_explicit_should_fix_does_not_bypass_reviewed_sha_validation(
        self, wt: Path
    ) -> None:
        result, verdict = _codex(wt, sha="stale-sha")
        optional = (
            consolidated_verdict(accepted=[("SHOULD_FIX", "blocking requirement")])
            .accepted[0]
            .model_copy(update={"adjudicated_fix": True})
        )
        verdict = verdict.model_copy(update={"accepted": [optional]})
        runner = RoleAwareClaudeRunner(_clean_role)

        outcome = _apply(
            wt,
            _client(wt),
            runner,
            codex=(result, verdict),
        )

        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert "verdict reviewed stale-sha but HEAD is" in (
            outcome.result.blocker.details
        )
        assert runner.roles == []
        assert load_ledger(wt / LEDGER_RELATIVE_PATH) is None

    def test_the_clients_worker_model_is_the_confirm_model(self, wt: Path) -> None:
        client = _client(wt).model_copy(update={"worker_model": "claude-sonnet-5-5"})
        runner = RoleAwareClaudeRunner(_clean_role)
        _apply(wt, client, runner)
        assert runner.argvs
        assert all(
            argv[-2:] == ["--model", "claude-sonnet-5-5"] for argv in runner.argvs
        )

    def test_without_a_worker_model_no_model_flag_is_passed(self, wt: Path) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)
        _apply(wt, _client(wt), runner)
        assert runner.argvs
        assert all("--model" not in argv for argv in runner.argvs)

    def test_unset_backend_runs_an_independent_claude_confirm(self, wt: Path) -> None:
        codex = _codex(wt)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner, codex=codex)

        assert runner.roles
        review = outcome.result.review
        assert review.convergence_mode == "clean"
        assert review.converged is True
        assert review.confirm_backend == "claude"
        assert review.rounds_run == 2
        assert review.final_round_clean_sha == _head(wt)
        assert outcome.verdict is codex[1]
        assert outcome.reviewer_label == CODEX_REVIEWER_LABEL
        ledger = _ledger(wt)
        assert ledger.status == "converged"
        assert ledger.last_clean_sha == _head(wt)
        assert ledger.loop_backend == "codex"
        assert ledger.confirm_backend == "claude"
        assert [(r.kind, r.backend) for r in ledger.rounds] == [
            ("loop", "codex"),
            ("confirm", "claude"),
        ]
        assert round_verdict_path(wt / LEDGER_RELATIVE_PATH, 2).exists()
        friction = outcome.result.friction_highlights
        assert any(
            line.startswith("review_round_1: kind=loop backend=codex")
            for line in friction
        )
        assert any(
            line.startswith("review_round_2: kind=confirm backend=claude")
            for line in friction
        )

    def test_failed_confirm_cannot_converge_on_resume(self, wt: Path) -> None:
        """#4393: a failed document still means the diff went unread."""

        def failed_role(role: str) -> ClaudeRunResult:
            doc = _doc_json(role=role, status="failed")
            return ClaudeRunResult(0, review_envelope(doc), "")

        client = _client(wt)
        runner = RoleAwareClaudeRunner(failed_role)
        first = _apply(wt, client, runner)
        replay = _resume(wt, client, runner)
        assert replay is not None
        for outcome in (first, replay):
            assert outcome.result.blocker is not None
            assert "failed_role:" in (outcome.result.blocker.details or "")
            assert outcome.result.review.converged is False
        assert _ledger(wt).last_clean_sha is None

    def test_only_the_five_fields_are_merged(self, wt: Path) -> None:
        result, verdict = _codex(wt)
        before = result.review.model_copy(update={"fix_cycles_used": 2})
        result = result.model_copy(update={"review": before})
        outcome = _apply(
            wt, _client(wt), RoleAwareClaudeRunner(_clean_role), codex=(result, verdict)
        )
        after = outcome.result.review
        assert after.fix_cycles_used == 2
        assert after.must_fix_initial == before.must_fix_initial
        assert after.should_fix == before.should_fix
        assert after.agents_run == before.agents_run
        AutoDevResult.model_validate(outcome.result.model_dump(mode="json"))

    def test_confirm_none_converges_on_the_loop_round(self, wt: Path) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt, confirm="none"), runner)
        assert runner.roles == []
        assert outcome.result.review.converged is True
        assert outcome.result.review.confirm_backend == "none"
        assert outcome.result.review.rounds_run == 1
        assert (
            "confirm_round_opt_out: review.confirm_backend=none"
            in outcome.result.friction_highlights
        )

    def test_a_sharded_loop_round_records_its_shard_tally(self, wt: Path) -> None:
        """#2867: the clean loop round stores the sharded cycle 0's tally."""
        result, verdict = _codex(wt)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(
            wt,
            _client(wt, confirm="none"),
            runner,
            codex=(result, _sharded(verdict, True, True, True)),
        )
        assert runner.roles == []
        assert outcome.result.review.converged is True
        (round_,) = _ledger(wt).rounds
        assert (round_.shard_count, round_.shards_reviewed) == (3, 3)

    def test_explicit_codex_is_not_independent(self, wt: Path) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt, confirm="codex"), runner)
        assert runner.roles == []
        assert outcome.result.review.converged is True
        assert outcome.result.review.confirm_backend == "codex"
        assert (
            "confirm_not_independent: confirm_backend=codex equals loop backend "
            "codex; no independent round ran"
        ) in outcome.result.friction_highlights

    def test_ledger_argument_sources(self, wt: Path) -> None:
        codex = _codex(wt)
        client = _client(wt, max_cycles=5)
        _apply(wt, client, RoleAwareClaudeRunner(_clean_role), codex=codex)
        ledger = _ledger(wt)
        assert ledger.ticket_id == "T-1"
        assert ledger.fork_point == live_merge_base(wt)
        assert ledger.checkpoint_3a_sha == _head(wt)
        assert ledger.max_cycles == client.review.effective_max_cycles == 5
        loop, confirm = ledger.rounds
        assert loop.reviewed_sha == codex[1].reviewed_sha
        assert loop.roster == [r.reviewer_role for r in codex[1].agents_run]
        assert ledger.frozen == frozen_counts_from_verdict(codex[1])
        assert confirm.reviewed_sha == _head(wt)
        assert confirm.roster

    def test_marker_names_claude_during_the_confirm(self, wt: Path) -> None:
        seen: list[tuple[str, str | None, str]] = []

        def _snapshot(_worktree: Path) -> None:
            marker = load_executor_blocked_markers()["test/T-1"]
            assert marker.client == "test"
            assert marker.ticket_id == "T-1"
            seen.append((marker.executor, marker.reviewer_role, marker.session_id))

        runner = RoleAwareClaudeRunner(_clean_role, side_effect=_snapshot)
        _apply(wt, _client(wt), runner)
        assert seen
        assert set(seen) == {("claude", "confirm", "sid-1")}


# ---------------------------------------------------------------------------
# The ledger-state table
# ---------------------------------------------------------------------------


class TestLedgerStates:
    def test_another_tickets_ledger_is_reset(self, wt: Path) -> None:
        write_ledger(wt, fresh_ledger(ticket_id="T-other", loop_backend="codex"))
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert ledger.ticket_id == "T-1"
        assert len(ledger.reset_history) == 1
        assert ledger.status == "converged"
        assert (
            "convergence_ledger_reset: ticket_mismatch"
            in outcome.result.friction_highlights
        )

    def test_a_rebased_branch_resets_the_ledger(self, wt: Path) -> None:
        commit_tracked_file(wt, "extra.py")
        write_ledger(wt, _codex_ledger(wt, (_head(wt), [round_finding()])))
        git_in(wt, "reset", "--hard", "HEAD~1")
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert len(ledger.reset_history) == 1
        assert ledger.status == "converged"
        assert (
            "convergence_ledger_reset: history_rewritten"
            in outcome.result.friction_highlights
        )

    def test_a_git_failure_checking_history_parks_as_a_ledger_error(
        self, wt: Path
    ) -> None:
        unknown_sha = "deadbeef" * 5
        path = write_ledger(wt, _codex_ledger(wt, (unknown_sha, [round_finding()])))
        before = path.read_text(encoding="utf-8")
        codex = _codex(wt)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner, codex=codex)
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert blocker.retry_eligible is True
        assert "git merge-base --is-ancestor failed" in blocker.details
        assert outcome.verdict is codex[1]
        assert runner.roles == []
        assert path.read_text(encoding="utf-8") == before

    def test_in_progress_is_resumed(self, wt: Path) -> None:
        write_ledger(wt, _codex_ledger(wt, (live_merge_base(wt), [round_finding()])))
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert [r.kind for r in ledger.rounds] == ["loop", "loop", "confirm"]
        assert ledger.status == "converged"

    def test_awaiting_confirm_at_head_skips_the_loop_record(self, wt: Path) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        assert [r.kind for r in _ledger(wt).rounds] == ["loop", "confirm"]

    def test_awaiting_confirm_elsewhere_records_a_new_candidate(self, wt: Path) -> None:
        write_ledger(wt, _awaiting_at(wt, live_merge_base(wt)))
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert [(r.kind, r.reviewed_sha) for r in ledger.rounds] == [
            ("loop", live_merge_base(wt)),
            ("loop", _head(wt)),
            ("confirm", _head(wt)),
        ]

    def test_converged_at_head_is_idempotent(self, wt: Path) -> None:
        path = write_ledger(wt, _converged_at(wt, _head(wt)))
        before = path.read_text(encoding="utf-8")
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner)
        assert runner.roles == []
        assert path.read_text(encoding="utf-8") == before
        assert outcome.result.review.converged is True
        assert outcome.result.review.rounds_run == 2

    def test_converged_with_a_moved_head_is_rereviewed(self, wt: Path) -> None:
        write_ledger(wt, _converged_at(wt, live_merge_base(wt)))
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert len(ledger.rounds) == 4
        assert ledger.last_clean_sha == _head(wt)

    def test_a_moved_head_never_consults_the_merge_tolerance(
        self, wt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Codex-lane pin (#2861): its post-loop reconcile passes no tolerance.

        The codex ledger is converged at the pre-merge tip and HEAD is then
        moved by a real default-branch merge git itself would write, a move
        the tip rule accepts on every backend (#2979). The ledger's fork point
        is the post-merge merge-base, so the identity check passes and
        ``reconcile_for_init`` reaches its moved-HEAD step.

        It runs right after a full codex loop reviewed HEAD, so it stays strict
        (an accepted limitation, ADR-0022): the precondition below proves the
        predicate would accept the move, so the codex gate passing no tolerance
        is the only thing that sends the ledger back to review. The ledger is
        re-reviewed and ``last_clean_sha`` never trails HEAD.
        """
        git_in(wt, "checkout", "feature")
        pre_merge = _head(wt)
        merge_origin_commit(wt, tmp_path / "main-clone", "main", MAIN_ONLY_FILE)
        assert _head(wt) != pre_merge
        assert len(git_in(wt, "rev-list", "--parents", "-n1", "HEAD").split()) == 3
        client = _client(wt)
        stale = _converged_at(wt, pre_merge)
        # Falsifiable: with the allow-list relaxed, a tolerance reaching the
        # codex gate would keep this exact ledger converged at the old sha.
        assert converged_across_tolerated_merge(
            stale,
            worktree=wt,
            head_sha=_head(wt),
            tolerance=tolerance_for_client(client),
        )
        write_ledger(wt, stale)
        _apply(wt, client, RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert ledger.last_clean_sha == _head(wt)
        assert len(ledger.rounds) > len(stale.rounds)

    def test_stopped_on_an_older_tip_reopens(self, wt: Path) -> None:
        write_ledger(wt, _codex_ledger(wt, (live_merge_base(wt), [operator_finding()])))
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert ledger.status == "converged"
        assert ledger.releases[-1].cause == "new_commits"

    def test_stopped_same_tip_releasable_is_released(self, wt: Path) -> None:
        write_ledger(wt, _codex_ledger(wt, (_head(wt), [operator_finding()])))
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        ledger = _ledger(wt)
        assert ledger.status == "converged"
        assert ledger.releases[-1].cause == "operator_action_done"

    def test_stopped_same_tip_terminal_parks(self, wt: Path) -> None:
        stalled = [
            (sha, [round_finding(summary=f"stalled {i}.{n}") for n in range(3)])
            for i, sha in enumerate(("stall-0", "stall-1", _head(wt)))
        ]
        path = write_ledger(wt, _codex_ledger(wt, *stalled))
        before = path.read_text(encoding="utf-8")
        codex = _codex(wt)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner, codex=codex)
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == "review_not_converging"
        assert blocker.retry_eligible is False
        assert "no_progress" in blocker.details
        assert outcome.result.review.converged is False
        assert outcome.verdict is codex[1]
        assert runner.roles == []
        assert path.read_text(encoding="utf-8") == before

    def test_stopped_same_tip_oscillation_parks(self, wt: Path) -> None:
        """#2797: an unsettled oscillation stop at HEAD parks on the codex path."""
        recurring = round_finding(summary="Recurring defect")
        oscillating = _codex_ledger(
            wt, ("osc-prior", [recurring]), (_head(wt), [recurring])
        )
        assert oscillating.status == "stopped"
        assert oscillating.stop_reason == "oscillation"
        path = write_ledger(wt, oscillating)
        before = path.read_text(encoding="utf-8")
        codex = _codex(wt)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner, codex=codex)
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == "review_not_converging"
        assert blocker.retry_eligible is False
        assert "oscillation" in blocker.details
        assert outcome.result.review.converged is False
        assert outcome.verdict is codex[1]
        assert runner.roles == []
        assert _ledger(wt).status == "stopped"
        assert path.read_text(encoding="utf-8") == before

    def test_a_foreign_loop_backend_parks_as_a_ledger_error(self, wt: Path) -> None:
        foreign = fresh_ledger(
            loop_backend="claude-native", fork_point=live_merge_base(wt)
        )
        for n in range(2):
            foreign, _ = record(
                foreign,
                round_finding(summary=f"foreign {n}"),
                sha=live_merge_base(wt),
                backend="claude-native",
            )
        assert len(foreign.rounds) == 2
        write_ledger(wt, foreign)
        client = _client(wt)
        codex = _codex(wt)
        outcome = _apply(wt, client, RoleAwareClaudeRunner(_clean_role), codex=codex)
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert "foreign convergence ledger" in blocker.details
        assert "--stage review" in blocker.details
        # The rejected ledger is the other loop's: its rounds, confirm backend
        # and friction must not leak onto this lane's park result.
        review = outcome.result.review
        assert review.rounds_run == codex[0].review.rounds_run
        assert review.rounds_run != len(foreign.rounds)
        assert (
            review.confirm_backend == codex_clean_confirm._resolved_confirm(client).name
        )
        assert review.confirm_backend != foreign.confirm_backend
        assert not any(
            line.startswith("review_round_")
            for line in outcome.result.friction_highlights
        )

    def test_a_reset_native_ledger_is_not_refused_as_foreign(self, wt: Path) -> None:
        """Another ticket's native ledger is reset to a fresh codex one, not parked."""
        write_ledger(
            wt, fresh_ledger(ticket_id="T-other", loop_backend="claude-native")
        )
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        assert outcome.result.blocker is None
        persisted = _ledger(wt)
        assert persisted.ticket_id == "T-1"
        assert persisted.loop_backend == "codex"
        assert len(persisted.reset_history) == 1

    def test_a_codex_ledger_restamped_by_a_native_init_is_still_accepted(
        self, wt: Path
    ) -> None:
        """A native ``converge init`` restamps the field; its codex loop round stays."""
        ledger = _codex_ledger(wt, (live_merge_base(wt), [round_finding()]))
        write_ledger(wt, ledger.model_copy(update={"loop_backend": "claude-native"}))
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        assert outcome.result.blocker is None
        persisted = _ledger(wt)
        assert persisted.status == "converged"
        assert persisted.loop_backend == "codex"


# ---------------------------------------------------------------------------
# Pre-loop resume
# ---------------------------------------------------------------------------


class TestResume:
    @pytest.mark.parametrize("severity", ["SHOULD_FIX", "NIT"])
    def test_a_resumed_confirm_with_only_sub_must_fix_findings_converges(
        self, wt: Path, severity: str
    ) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        runner = RoleAwareClaudeRunner(_only_role(severity, _SHOULD_FIX_SUMMARY))
        outcome = _resume(wt, _client(wt), runner)
        assert outcome is not None
        assert runner.roles
        _assert_converged_on_sub_must_fix(outcome, wt, severity)

    def test_a_resumed_confirm_resurfacing_a_settled_finding_converges_unblocked(
        self, wt: Path
    ) -> None:
        """An operator-settled MUST_FIX the confirm re-reports is not a blocker.

        The engine classifies the resurfaced identity as settled and converges
        the ledger; the result must agree with it. With no codex result on the
        resume path, a blocked Claude result would otherwise be paired with a
        converged ledger.
        """
        fixed = round_finding("MUST_FIX", _MUST_FIX_SUMMARY, file="feature.py")
        ledger = _codex_ledger(wt, (live_merge_base(wt), [fixed]), (_head(wt), []))
        assert ledger.awaiting_confirm_sha == _head(wt)
        target = SettleTarget(
            severity="MUST_FIX", file="feature.py", summary=_MUST_FIX_SUMMARY
        )
        ledger, report = operator_settle(
            ledger, [target], actor="operator", reason="false positive", now=NOW
        )
        assert len(report.settled) == 1
        write_ledger(wt, ledger)
        runner = RoleAwareClaudeRunner(_only_role("MUST_FIX", _MUST_FIX_SUMMARY))

        outcome = _resume(wt, _client(wt), runner)

        assert outcome is not None
        assert runner.roles
        assert _ledger(wt).status == "converged"
        assert outcome.result.blocker is None
        assert outcome.result.status == "stage_complete"
        assert outcome.result.review.converged is True
        assert outcome.verdict is not None
        assert outcome.verdict.blocking is False
        assert outcome.verdict.must_fix == []
        assert [item.disposition for item in outcome.verdict.accepted] == ["rejected"]

    def test_awaiting_at_head_runs_only_the_confirm(self, wt: Path) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _resume(wt, _client(wt), runner)
        assert outcome is not None
        assert runner.roles
        assert outcome.reviewer_label == "Claude"
        assert outcome.verdict is not None
        assert outcome.result.review.converged is True
        assert "clean_confirm_resumed" in outcome.result.friction_highlights
        assert _ledger(wt).status == "converged"

    @pytest.mark.parametrize(
        "case",
        [
            "other_sha",
            "in_progress",
            "absent",
            "corrupt",
            "foreign_loop_backend",
            "other_ticket",
            "other_fork_point",
        ],
    )
    def test_every_other_state_runs_the_loop(self, wt: Path, case: str) -> None:
        path = wt / LEDGER_RELATIVE_PATH
        if case == "other_sha":
            write_ledger(wt, _awaiting_at(wt, live_merge_base(wt)))
        elif case == "foreign_loop_backend":
            write_ledger(wt, _awaiting_at_head_with(wt, loop_backend="opencode"))
        elif case == "other_ticket":
            write_ledger(wt, _awaiting_at_head_with(wt, ticket_id="T-other"))
        elif case == "other_fork_point":
            write_ledger(wt, _awaiting_at_head_with(wt, fork_point="not-the-fork"))
        elif case == "in_progress":
            write_ledger(
                wt, _codex_ledger(wt, (live_merge_base(wt), [round_finding()]))
            )
        elif case == "corrupt":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{not json", encoding="utf-8")
        runner = RoleAwareClaudeRunner(_clean_role)
        assert _resume(wt, _client(wt), runner) is None
        assert runner.roles == []

    @pytest.mark.parametrize(
        ("choice", "friction"),
        [
            ("none", "confirm_round_opt_out: review.confirm_backend=none"),
            (
                "codex",
                "confirm_not_independent: confirm_backend=codex equals loop "
                "backend codex; no independent round ran",
            ),
        ],
    )
    def test_a_changed_confirm_backend_is_honoured_on_requeue(
        self, wt: Path, choice: ConfirmBackend, friction: str
    ) -> None:
        # The ledger was created while the client resolved to claude.
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        client = _client(wt, confirm=choice)
        runner = RoleAwareClaudeRunner(_clean_role)

        assert _resume(wt, client, runner) is None
        outcome = _apply(wt, client, runner)

        assert runner.roles == []
        assert outcome.result.blocker is None
        assert outcome.result.review.converged is True
        assert outcome.result.review.confirm_backend == choice
        assert friction in outcome.result.friction_highlights
        ledger = _ledger(wt)
        assert ledger.status == "converged"
        assert ledger.confirm_backend == choice
        assert ledger.confirm_failures == []

    def test_a_dirty_confirm_reruns_the_loop_on_requeue(self, wt: Path) -> None:
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role))
        assert _ledger(wt).status != "awaiting_confirm"
        assert _resume(wt, _client(wt), RoleAwareClaudeRunner(_clean_role)) is None

    def test_a_bookkeeping_failure_during_resume_parks(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))

        def _fail(*_args: object, **_kwargs: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.codex_clean_ledger.save_ledger", _fail)
        outcome = _resume(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        assert outcome is not None
        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert outcome.verdict is None
        assert outcome.reviewer_label == "Claude"


class TestResumeNonSuccess:
    """A resumed confirm that does not converge: same contracts as the loop path."""

    def test_a_missing_binary_counts_an_outage_and_escalates_at_the_cap(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: None)
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        runner = RoleAwareClaudeRunner(_clean_role)

        first = _resume(wt, _client(wt), runner)
        assert first is not None
        blocker = first.result.blocker
        assert blocker is not None
        assert blocker.reason == "confirm_backend_unavailable"
        assert blocker.retry_eligible is True
        assert first.verdict is None
        assert first.reviewer_label == "Claude"
        ledger = _ledger(wt)
        assert len(ledger.confirm_failures) == 1
        assert ledger.status == "awaiting_confirm"

        outcomes = [first, *(_resume(wt, _client(wt), runner) for _ in range(3))]
        reasons = [o.result.blocker.reason for o in outcomes if o and o.result.blocker]
        assert reasons == ["confirm_backend_unavailable"] * 3 + ["agent_block"]
        assert runner.roles == []
        assert len(_ledger(wt).confirm_failures) == 4

    def test_every_role_timing_out_is_not_an_outage(self, wt: Path) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        outcome = _resume(wt, _client(wt), RoleAwareClaudeRunner(_timeout_role))
        assert outcome is not None
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_REVIEW_UNPARSEABLE
        assert blocker.retry_eligible is True
        assert "codex_timeout" in blocker.details
        assert blocker.details.startswith(CLAUDE_BACKEND_DETAILS_PREFIX)
        assert outcome.reviewer_label == "Claude"
        ledger = _ledger(wt)
        assert ledger.confirm_failures == []
        assert ledger.status == "awaiting_confirm"

    def test_a_must_fix_parks_with_the_claude_verdict(self, wt: Path) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        outcome = _resume(wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role))
        assert outcome is not None
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert outcome.reviewer_label == "Claude"
        assert outcome.verdict is not None
        assert outcome.verdict.blocking is True
        summaries = {item.finding.summary for item in outcome.verdict.accepted}
        assert _MUST_FIX_SUMMARY in summaries
        assert outcome.result.review.converged is False
        assert _ledger(wt).status != "awaiting_confirm"


class TestDirtyConfirmFeedbackContract:
    """#2807: the state a dirty confirm leaves for the codex re-entry reader.

    ``cw.codex_confirm_feedback`` reads the ledger and the round verdict file
    and never changes the gate, so these pin what it depends on.
    """

    def test_a_dirty_confirm_leaves_an_open_ledger_and_a_readable_verdict(
        self, wt: Path
    ) -> None:
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role))
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert outcome.reviewer_label == "Claude"
        ledger = _ledger(wt)
        assert ledger.status == "in_progress"
        assert ledger.fix_cycles_used == 1
        last = ledger.rounds[-1]
        assert (last.kind, last.clean, last.reviewed_sha) == (
            "confirm",
            False,
            _head(wt),
        )
        assert last.new_fix > 0
        persisted = load_bound_round_verdict(
            wt / LEDGER_RELATIVE_PATH, last.round, last.verdict_sha256
        )
        assert persisted is not None
        summaries = {item.finding.summary for item in persisted.accepted}
        assert _MUST_FIX_SUMMARY in summaries

    def test_the_dirty_park_drops_friction_added_to_the_loop_result(
        self, wt: Path
    ) -> None:
        """Why the caller appends its feedback tokens after the final gate.

        A dirty confirm parks with the Claude round's own result, so a token
        added to the codex loop result before the gate never reaches it.
        """
        result, verdict = _codex(wt)
        tagged = result.model_copy(
            update={"friction_highlights": ["claude_confirm_feedback: round=2"]}
        )
        outcome = _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_must_fix_role),
            codex=(tagged, verdict),
        )
        assert outcome.result.blocker is not None
        assert not any(
            line.startswith("claude_confirm_feedback")
            for line in outcome.result.friction_highlights
        )


# ---------------------------------------------------------------------------
# Claude unreachable: confirm_backend_unavailable, escalating at the cap
# ---------------------------------------------------------------------------


def _assert_unavailable(outcome: CleanConfirmOutcome, wt: Path, cause: str) -> None:
    assert outcome.result.status == "blocked"
    blocker = outcome.result.blocker
    assert blocker is not None
    assert blocker.reason == "confirm_backend_unavailable"
    assert blocker.retry_eligible is True
    assert blocker.details.startswith(CLAUDE_BACKEND_DETAILS_PREFIX + cause)
    assert outcome.result.review.converged is False
    assert f"clean_confirm_backend_unavailable: cause={cause}" in (
        outcome.result.friction_highlights
    )
    ledger = _ledger(wt)
    assert ledger.status == "awaiting_confirm"
    assert [f.cause for f in ledger.confirm_failures] == [cause]


class TestOutage:
    def test_binary_missing(self, wt: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: None)
        codex = _codex(wt)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner, codex=codex)
        _assert_unavailable(outcome, wt, "binary_missing")
        assert runner.roles == []
        assert outcome.verdict is codex[1]

    def test_every_role_a_backend_error(self, wt: Path) -> None:
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_error_role))
        _assert_unavailable(outcome, wt, "backend_error")
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.details.count(CLAUDE_BACKEND_DETAILS_PREFIX) == 1
        stored = _ledger(wt).confirm_failures[-1].detail
        assert not stored.startswith(CLAUDE_BACKEND_DETAILS_PREFIX)

    def test_the_escalated_backend_error_carries_the_prefix_once(
        self, wt: Path
    ) -> None:
        runner = RoleAwareClaudeRunner(_error_role)
        outcomes = [_apply(wt, _client(wt), runner) for _ in range(4)]
        reasons = [o.result.blocker.reason for o in outcomes if o.result.blocker]
        assert reasons == ["confirm_backend_unavailable"] * 3 + ["agent_block"]
        escalated = outcomes[-1].result.blocker
        assert escalated is not None
        assert escalated.details.count(CLAUDE_BACKEND_DETAILS_PREFIX) == 1
        for failure in _ledger(wt).confirm_failures:
            assert not failure.detail.startswith(CLAUDE_BACKEND_DETAILS_PREFIX)

    def test_a_crashing_call(self, wt: Path) -> None:
        def _crash(role: str) -> ClaudeRunResult:
            msg = f"spawn failed for {role}"
            raise OSError(msg)

        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_crash))
        _assert_unavailable(outcome, wt, "crash")

    def test_blocked_then_requeueable_once_the_binary_is_restored(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Acceptance 2: an outage blocks, and a requeue after the fix converges."""
        runner = RoleAwareClaudeRunner(_clean_role)
        monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: None)
        for expected in (1, 2):
            outcome = _apply(wt, _client(wt), runner)
            assert outcome.result.status == "blocked"
            assert len(_ledger(wt).confirm_failures) == expected
        assert runner.roles == []

        monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")
        resumed = _resume(wt, _client(wt), runner)

        assert resumed is not None
        assert runner.roles
        assert resumed.result.status != "blocked"
        assert resumed.result.blocker is None
        assert resumed.result.review.converged is True
        ledger = _ledger(wt)
        assert ledger.status == "converged"
        assert ledger.last_clean_sha == _head(wt)
        # The outage history stays on the ledger; it does not block convergence.
        assert len(ledger.confirm_failures) == 2

    def test_the_fourth_same_cause_failure_escalates(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: None)
        runner = RoleAwareClaudeRunner(_clean_role)
        outcomes = [_apply(wt, _client(wt), runner) for _ in range(4)]
        reasons = [o.result.blocker.reason for o in outcomes if o.result.blocker]
        assert reasons == ["confirm_backend_unavailable"] * 3 + ["agent_block"]
        last = outcomes[-1].result.blocker
        assert last is not None
        assert last.retry_eligible is False
        assert len(_ledger(wt).confirm_failures) == 4


# ---------------------------------------------------------------------------
# A round that could not complete on a healthy backend: nothing recorded
# ---------------------------------------------------------------------------


def _first_role_fails(
    bad: Callable[[str], ClaudeRunResult],
) -> Callable[[str], ClaudeRunResult]:
    """The first role answers with *bad*; every later role answers clean."""
    seen: list[str] = []

    def _respond(role: str) -> ClaudeRunResult:
        seen.append(role)
        return bad(role) if len(seen) == 1 else _clean_role(role)

    return _respond


class TestHealthyBackendFailures:
    # The synthesized codex_* contract (docs/headless-contract.md, retry_eligible:
    # true only when a failed role was transient, else null = orchestrator
    # triage). No document at all is codex_review_unparseable; the per-role
    # cause stays in details. A reviewer whose findings were discarded unread
    # is only called out as such when other roles still produced documents.
    @pytest.mark.parametrize(
        ("make_respond", "reason", "retry_eligible", "role_cause"),
        [
            (lambda: _timeout_role, CODEX_REVIEW_UNPARSEABLE, True, "codex_timeout"),
            (
                lambda: _discarding_role,
                CODEX_REVIEW_UNPARSEABLE,
                None,
                "codex_review_unparseable",
            ),
            (
                partial(_first_role_fails, _discarding_role),
                CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS,
                None,
                "codex_review_unparseable",
            ),
            (
                partial(_first_role_fails, _error_role),
                CODEX_REVIEW_PARTIAL,
                None,
                "codex_error",
            ),
            (
                partial(_first_role_fails, _timeout_role),
                CODEX_REVIEW_PARTIAL,
                True,
                "codex_timeout",
            ),
        ],
        ids=[
            "timeout",
            "discarded_all",
            "discarded_some",
            "partial_error",
            "partial_timeout",
        ],
    )
    def test_the_round_is_returned_unchanged(
        self,
        wt: Path,
        make_respond: Callable[[], Callable[[str], ClaudeRunResult]],
        reason: str,
        retry_eligible: bool | None,
        role_cause: str,
    ) -> None:
        # Built per run: ``_first_role_fails`` keeps call state, which must not
        # outlive one run of the case.
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(make_respond()))
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == reason
        assert blocker.retry_eligible is retry_eligible
        assert role_cause in blocker.details
        assert blocker.details.startswith(CLAUDE_BACKEND_DETAILS_PREFIX)
        assert outcome.reviewer_label == "Claude"
        assert outcome.result.review.convergence_mode is None
        ledger = _ledger(wt)
        assert ledger.status == "awaiting_confirm"
        assert ledger.confirm_failures == []
        assert [r.kind for r in ledger.rounds] == ["loop"]

    def test_an_exhausted_budget_never_counts_as_an_outage(self, wt: Path) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)
        for _ in range(5):
            outcome = _apply(wt, _client(wt), runner, deadline=time.monotonic() - 1.0)
            blocker = outcome.result.blocker
            assert blocker is not None
            assert blocker.reason == CODEX_REVIEW_UNPARSEABLE
            assert blocker.retry_eligible is True
        assert runner.roles == []
        ledger = _ledger(wt)
        assert ledger.confirm_failures == []
        assert ledger.status == "awaiting_confirm"

    def test_a_live_budget_reaches_the_roles(self, wt: Path) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner, deadline=time.monotonic() + 3600)
        assert outcome.result.review.converged is True
        assert runner.timeouts
        for timeout in runner.timeouts:
            assert isinstance(timeout, int)
            assert 0 < timeout <= 3600

    def test_no_deadline_leaves_the_roles_unbounded(self, wt: Path) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)
        outcome = _apply(wt, _client(wt), runner, deadline=None)
        assert outcome.result.review.converged is True
        assert runner.timeouts
        assert all(timeout is None for timeout in runner.timeouts)

    def test_a_mutating_reviewer_parks_and_never_escalates(self, wt: Path) -> None:
        writes: list[str] = []

        def _hook(worktree: Path) -> None:
            name = f"hook-{len(writes)}.txt"
            writes.append(name)
            (worktree / name).write_text("x\n", encoding="utf-8")

        runner = RoleAwareClaudeRunner(_clean_role, side_effect=_hook)
        for _ in range(5):
            outcome = _apply(wt, _client(wt), runner)
            blocker = outcome.result.blocker
            assert blocker is not None
            assert blocker.reason == CODEX_REVIEW_WORKTREE_MUTATED
            assert blocker.retry_eligible is False
            assert outcome.verdict is None
        ledger = _ledger(wt)
        assert ledger.status == "awaiting_confirm"
        assert ledger.confirm_failures == []
        assert all((wt / name).exists() for name in writes)


# ---------------------------------------------------------------------------
# #2984: a Claude confirm round that contests a decided constraint
# ---------------------------------------------------------------------------

_CONTEST_QUOTE = "Non-goal: keep the legacy constant. It overflows at runtime."


def _contesting_role(role: str) -> ClaudeRunResult:
    """Every role raises the same MUST_FIX, marked as contesting a decision."""
    findings = [
        {
            **_finding("MUST_FIX", _MUST_FIX_SUMMARY),
            "contests_decision": _CONTEST_QUOTE,
        }
    ]
    return ClaudeRunResult(
        0, review_envelope(_doc_json(role=role, findings=findings)), ""
    )


class TestContestedConfirmRound:
    def test_a_contested_round_takes_the_healthy_failure_path(self, wt: Path) -> None:
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_contesting_role))

        blocker = outcome.result.blocker
        assert outcome.result.status == "blocked"
        assert blocker is not None
        assert blocker.reason == "review_operator_actionable"
        assert "OPERATOR DECISION REQUIRED" in blocker.details
        assert _CONTEST_QUOTE in blocker.details
        assert outcome.reviewer_label == "Claude"
        assert outcome.verdict is not None
        assert has_held_findings(outcome.verdict)

    def test_no_ledger_round_is_recorded_and_the_confirm_stays_pending(
        self, wt: Path
    ) -> None:
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_contesting_role))

        ledger = _ledger(wt)
        assert ledger.status == "awaiting_confirm"
        assert ledger.confirm_failures == []
        assert [r.kind for r in ledger.rounds] == ["loop"]
        assert ledger.settled == []


# ---------------------------------------------------------------------------
# #3793: a Claude confirm round whose finding rests on an unrun check
# ---------------------------------------------------------------------------

_REPRODUCED_SUMMARY = "feature constant overflows"


def _gap_finding() -> dict[str, object]:
    return {**_finding("MUST_FIX", _MUST_FIX_SUMMARY), "evidence_gap": _EVIDENCE_GAP}


def _gap_role(role: str) -> ClaudeRunResult:
    """Every role raises the same MUST_FIX, marked as resting on an unrun check."""
    return ClaudeRunResult(
        0, review_envelope(_doc_json(role=role, findings=[_gap_finding()])), ""
    )


def _gap_and_reproduced_role(role: str) -> ClaudeRunResult:
    """The gap finding plus a reproduced, unmarked MUST_FIX on a distinct anchor."""
    reproduced = _finding_payload(
        severity="MUST_FIX",
        file="feature.py",
        line_start=None,
        line_end=None,
        summary=_REPRODUCED_SUMMARY,
        evidence="x = 1",
    )
    findings = [_gap_finding(), reproduced]
    return ClaudeRunResult(
        0, review_envelope(_doc_json(role=role, findings=findings)), ""
    )


class TestEvidenceGapConfirmRound:
    def test_a_pure_gap_round_parks_for_the_operator_without_a_ledger_round(
        self, wt: Path
    ) -> None:
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_gap_role))

        blocker = outcome.result.blocker
        assert outcome.result.status == "blocked"
        assert blocker is not None
        assert blocker.reason == "review_operator_actionable"
        assert "OPERATOR EVIDENCE REQUIRED" in blocker.details
        assert _EVIDENCE_GAP in blocker.details
        assert outcome.reviewer_label == "Claude"
        assert outcome.verdict is not None
        assert has_held_findings(outcome.verdict, "evidence_gap")
        ledger = _ledger(wt)
        assert ledger.status == "awaiting_confirm"
        assert [r.kind for r in ledger.rounds] == ["loop"]

    def test_a_mixed_round_repairs_the_reproduced_finding_first(self, wt: Path) -> None:
        """A gap beside a reproduced MUST_FIX repairs first (#3823).

        The reproduced finding is fixed before the gap is judged, so the confirm
        round records a fix and the gap is carried as ledger memory instead of
        stopping the ledger. The codex park still blocks on the verdict.
        """
        outcome = _apply(
            wt, _client(wt), RoleAwareClaudeRunner(_gap_and_reproduced_role)
        )

        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert "convergence ledger stopped" not in blocker.details
        assert outcome.verdict is not None
        assert has_held_findings(outcome.verdict, "evidence_gap")
        assert [f.summary for f in outcome.verdict.must_fix] == [_REPRODUCED_SUMMARY]
        ledger = _ledger(wt)
        assert ledger.status == "in_progress"
        assert [entry.rationale for entry in ledger.held] == [_EVIDENCE_GAP]
        confirm = ledger.rounds[-1]
        assert confirm.kind == "confirm"
        assert confirm.new_fix >= 1
        assert confirm.new_operator_action == 0
        assert confirm.new_held == 1

    def test_a_clean_loop_over_a_carried_gap_parks_operator_actionable(
        self, wt: Path
    ) -> None:
        """A clean codex loop round over a carried gap parks it (#3823, R7).

        An earlier mixed round repaired the reproduced finding and carried the
        gap as ledger memory. The next loop round is clean, so the ledger would
        stop on the gap. The park names the unrun check and never runs the
        confirm, a repair worker, or the generic ``review_not_converging`` stop.
        """
        fix = round_finding("MUST_FIX", _REPRODUCED_SUMMARY, file="feature.py")
        write_ledger(wt, _codex_ledger(wt, (_head(wt), [fix, held_gap()])))

        def _must_not_run(role: str) -> ClaudeRunResult:
            message = f"confirm must not run; {role} was called"
            raise AssertionError(message)

        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_must_not_run))

        blocker = outcome.result.blocker
        assert outcome.result.status == "blocked"
        assert blocker is not None
        assert blocker.reason == "review_operator_actionable"
        assert blocker.retry_eligible is False
        assert "OPERATOR EVIDENCE REQUIRED" in blocker.details
        assert GAP_SUMMARY in blocker.details
        assert GAP_RATIONALE in blocker.details
        assert outcome.result.review.converged is False
        ledger = _ledger(wt)
        assert ledger.status == "stopped"
        assert ledger.stop_reason == "operator_action"
        assert [entry.rationale for entry in ledger.held] == [GAP_RATIONALE]

    def test_a_released_contest_stop_still_parks_on_the_unnamed_gap(
        self, wt: Path
    ) -> None:
        """A contest stop that never named the gap keeps it across the release.

        The mixed round carried the gap, then a contest stopped the ledger on its
        own identity. The same-tip requeue releases that stop (#3823, item 6:
        the gap was not named, so it stays held), and the next clean loop round
        parks on the gap instead of converging unverified.
        """
        fix = round_finding("MUST_FIX", _REPRODUCED_SUMMARY, file="feature.py")
        head = _head(wt)
        stopped = _codex_ledger(
            wt, (head, [fix, held_gap()]), (head, [operator_finding()])
        )
        assert stopped.status == "stopped"
        write_ledger(wt, stopped)

        def _must_not_run(role: str) -> ClaudeRunResult:
            message = f"confirm must not run; {role} was called"
            raise AssertionError(message)

        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_must_not_run))

        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == "review_operator_actionable"
        assert "OPERATOR EVIDENCE REQUIRED" in blocker.details
        assert GAP_SUMMARY in blocker.details
        ledger = _ledger(wt)
        assert ledger.releases[-1].cause == "operator_action_done"
        assert ledger.stop_identities == [gap_identity()]
        assert ledger.last_clean_sha is None

    def test_a_contest_beside_a_held_gap_is_not_a_held_stop(self) -> None:
        """``_is_held_stop`` needs every stop identity held; contests differ."""
        contest_and_gap, report = record(
            fresh_ledger(loop_backend="codex"),
            operator_finding("Contested"),
            held_gap(),
            sha="sha-1",
            backend="codex",
        )
        assert report.decision == "stop_operator_action"
        assert outstanding_held(contest_and_gap)
        assert (
            codex_clean_confirm._is_held_stop(contest_and_gap, report.decision) is False
        )
        held_only, held_report = record(
            fresh_ledger(loop_backend="codex"), held_gap(), sha="sha-1", backend="codex"
        )
        assert (
            codex_clean_confirm._is_held_stop(held_only, held_report.decision) is True
        )
        assert codex_clean_confirm._is_held_stop(held_only, "continue") is False


# ---------------------------------------------------------------------------
# A Claude MUST_FIX
# ---------------------------------------------------------------------------


class TestMustFix:
    def test_a_dirty_confirm_parks_with_the_claude_verdict(self, wt: Path) -> None:
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role))
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert blocker.details.startswith(
            CLAUDE_BACKEND_DETAILS_PREFIX + "## Claude Review Verdict"
        )
        assert outcome.reviewer_label == "Claude"
        assert outcome.verdict is not None
        assert outcome.verdict.blocking is True
        assert outcome.result.review.converged is False
        ledger = _ledger(wt)
        assert ledger.status == "in_progress"
        confirm = ledger.rounds[-1]
        assert confirm.kind == "confirm"
        assert confirm.clean is False
        assert confirm.new_fix >= 1
        assert {e.outcome for e in ledger.settled} == {"defer"}
        assert all(e.identity.severity == "SHOULD_FIX" for e in ledger.settled)
        assert round_verdict_path(wt / LEDGER_RELATIVE_PATH, 2).exists()

    def test_a_stopping_confirm_appends_the_release_hint(self, wt: Path) -> None:
        write_ledger(
            wt,
            _codex_ledger(wt, (live_merge_base(wt), [round_finding()]), max_cycles=1),
        )
        outcome = _apply(
            wt, _client(wt, max_cycles=1), RoleAwareClaudeRunner(_must_fix_role)
        )
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert "convergence ledger stopped (max_cycles); release:" in blocker.details
        assert _ledger(wt).status == "stopped"


# ---------------------------------------------------------------------------
# Bookkeeping failures: a typed, retry-eligible park, never a raise
# ---------------------------------------------------------------------------


def _assert_ledger_error(
    outcome: CleanConfirmOutcome, codex: tuple[AutoDevResult, ReviewVerdict]
) -> None:
    blocker = outcome.result.blocker
    assert blocker is not None
    assert blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
    assert blocker.retry_eligible is True
    assert outcome.verdict is codex[1]
    assert outcome.reviewer_label == CODEX_REVIEWER_LABEL
    assert outcome.result.review.convergence_mode == "clean"
    assert outcome.result.review.converged is False
    assert any(
        line.startswith("convergence_bookkeeping_failed: ")
        for line in outcome.result.friction_highlights
    )


class TestBookkeeping:
    def test_a_failed_save(self, wt: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _fail(*_args: object, **_kwargs: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.codex_clean_ledger.save_ledger", _fail)
        codex = _codex(wt)
        outcome = _apply(
            wt, _client(wt), RoleAwareClaudeRunner(_clean_role), codex=codex
        )
        _assert_ledger_error(outcome, codex)
        assert "OSError: disk full" in (outcome.result.blocker.details or "")
        assert outcome.result.review.rounds_run is None

    @staticmethod
    def _fail_round_verdict_save(monkeypatch: pytest.MonkeyPatch) -> None:
        def _fail(*_args: object, **_kwargs: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.codex_clean_confirm.save_round_verdict", _fail)

    @staticmethod
    def _assert_findings_survive(
        blocker: Blocker | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert blocker is not None
        assert blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert blocker.retry_eligible is True
        assert "OSError: disk full" in blocker.details
        assert f"MUST_FIX feature.py:1 {_MUST_FIX_SUMMARY}" in blocker.details
        assert f"SHOULD_FIX feature.py:1 {_SHOULD_FIX_SUMMARY}" in blocker.details
        logged = [r.getMessage() for r in caplog.records]
        assert any(_MUST_FIX_SUMMARY in message for message in logged)

    def test_a_failed_round_verdict_save_keeps_the_claude_findings(
        self,
        wt: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._fail_round_verdict_save(monkeypatch)
        codex = _codex(wt)
        with caplog.at_level("INFO", logger="cw.codex_clean_confirm"):
            outcome = _apply(
                wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role), codex=codex
            )
        self._assert_findings_survive(outcome.result.blocker, caplog)
        assert outcome.verdict is codex[1]
        assert outcome.result.review.converged is False

    def test_a_failed_round_verdict_save_on_resume_keeps_the_claude_findings(
        self,
        wt: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        self._fail_round_verdict_save(monkeypatch)
        with caplog.at_level("INFO", logger="cw.codex_clean_confirm"):
            outcome = _resume(wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role))
        assert outcome is not None
        self._assert_findings_survive(outcome.result.blocker, caplog)
        assert outcome.verdict is None
        assert outcome.reviewer_label == "Claude"

    def test_a_failure_after_the_ledger_is_saved_carries_no_findings(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Once persisted the findings live in the ledger, not in the blocker."""

        real = codex_clean_confirm._finish
        calls: list[int] = []

        def _finish_once_fails(*args: object, **kwargs: object) -> AutoDevResult:
            calls.append(1)
            if len(calls) == 1:
                msg = "finalize failed"
                raise ValueError(msg)
            return real(*args, **kwargs)

        monkeypatch.setattr("cw.codex_clean_confirm._finish", _finish_once_fails)
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        outcome = _resume(wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role))
        assert outcome is not None
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert _MUST_FIX_SUMMARY not in blocker.details
        assert "finalize failed" in blocker.details
        assert len(calls) == 2

    def test_an_unreadable_ledger(self, wt: Path) -> None:
        path = wt / LEDGER_RELATIVE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        codex = _codex(wt)
        outcome = _apply(
            wt, _client(wt), RoleAwareClaudeRunner(_clean_role), codex=codex
        )
        _assert_ledger_error(outcome, codex)

    def test_a_merge_base_failure(self, wt: Path) -> None:
        codex = _codex(wt)
        outcome = _apply(
            wt,
            _client(wt, default_branch="no-such-branch"),
            RoleAwareClaudeRunner(_clean_role),
            codex=codex,
        )
        _assert_ledger_error(outcome, codex)
        details = outcome.result.blocker.details or ""
        assert "merge-base" in details
        assert "origin/no-such-branch" in details

    def test_a_verdict_for_another_sha(self, wt: Path) -> None:
        codex = _codex(wt, sha=live_merge_base(wt))
        outcome = _apply(
            wt, _client(wt), RoleAwareClaudeRunner(_clean_role), codex=codex
        )
        _assert_ledger_error(outcome, codex)
        assert not (wt / LEDGER_RELATIVE_PATH).exists()


class TestSnapshotContextReachesTheConfirmPass:
    """#3712: the context the caller passes is the one the confirm pass resolves."""

    _CTX = SnapshotContext(operator_ids=("op",), operator_login="op", github=False)

    @staticmethod
    def _spy_prepare(monkeypatch: pytest.MonkeyPatch) -> list[SnapshotContext]:
        real = claude_review_core._prepare_review_pass
        seen: list[SnapshotContext] = []

        def _spy(*args: object, **kwargs: Any) -> object:
            seen.append(kwargs["snapshots"])
            return real(*args, **kwargs)

        monkeypatch.setattr("cw.claude_review.core._prepare_review_pass", _spy)
        return seen

    def test_apply_clean_confirm_passes_the_context_through(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._spy_prepare(monkeypatch)

        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role), snapshots=self._CTX)

        assert seen == [self._CTX]
        assert seen[0] is self._CTX

    def test_resume_pending_confirm_passes_the_context_through(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        seen = self._spy_prepare(monkeypatch)

        outcome = _resume(
            wt, _client(wt), RoleAwareClaudeRunner(_clean_role), self._CTX
        )

        assert outcome is not None
        assert seen == [self._CTX]
        assert seen[0] is self._CTX


class TestToleratedPaths:
    """The confirm round hands the client's tolerated paths to the reviewer (#3693)."""

    @staticmethod
    def _spy_tolerated(monkeypatch: pytest.MonkeyPatch) -> list[object]:
        real = codex_clean_confirm.run_claude_review
        seen: list[object] = []

        def _spy(**kwargs: object) -> object:
            seen.append(kwargs["tolerated"])
            return real(**kwargs)

        monkeypatch.setattr("cw.codex_clean_confirm.run_claude_review", _spy)
        return seen

    def test_the_confirm_round_passes_the_client_tolerated_paths(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _client(wt, tolerated=(".codex/config.toml",))
        seen = self._spy_tolerated(monkeypatch)

        _apply(wt, client, RoleAwareClaudeRunner(_clean_role))

        assert seen == [frozenset(client.review.tolerated_worktree_paths)]
        assert seen == [frozenset({".codex/config.toml"})]

    def test_an_unconfigured_client_passes_an_empty_set(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._spy_tolerated(monkeypatch)

        _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))

        assert seen == [frozenset()]


class TestDiffBasePin:
    """The codex lane pins ``diff_base`` from the live merge-base (#2800)."""

    @staticmethod
    def _spy_base_refs(monkeypatch: pytest.MonkeyPatch) -> list[object]:
        real = codex_clean_confirm.run_claude_review
        seen: list[object] = []

        def _spy(**kwargs: object) -> object:
            seen.append(kwargs["base_ref"])
            return real(**kwargs)

        monkeypatch.setattr("cw.codex_clean_confirm.run_claude_review", _spy)
        return seen

    def test_the_confirm_diffs_from_the_pin_after_a_merge_of_main(
        self, wt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        merged = branch_that_merged_main(wt, tmp_path / "main-clone")
        seen = self._spy_base_refs(monkeypatch)

        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))

        assert outcome.result.review.converged is True
        assert seen == [merged.merge_base]
        assert merged.merge_base == live_merge_base(wt)
        assert _ledger(wt).diff_base == merged.merge_base

    def test_a_loop_round_persists_the_pin(self, wt: Path) -> None:
        _apply(wt, _client(wt), RoleAwareClaudeRunner(_timeout_role))

        ledger = _ledger(wt)
        assert ledger.status == "awaiting_confirm"
        assert [r.kind for r in ledger.rounds] == ["loop"]
        assert ledger.diff_base == live_merge_base(wt)

    def test_a_resumed_legacy_ledger_is_pinned_on_disk(
        self, wt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        merged = branch_that_merged_main(wt, tmp_path / "main-clone")
        write_ledger(wt, _awaiting_at(wt, _head(wt)))
        assert _ledger(wt).diff_base is None
        seen = self._spy_base_refs(monkeypatch)

        outcome = _resume(wt, _client(wt), RoleAwareClaudeRunner(_timeout_role))

        assert outcome is not None
        assert seen == [merged.merge_base]
        ledger = _ledger(wt)
        assert ledger.status == "awaiting_confirm"
        assert ledger.diff_base == merged.merge_base

    def test_an_awaiting_ledger_already_pinned_is_not_rewritten_before_confirm(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pinned = _awaiting_at(wt, _head(wt)).model_copy(
            update={"diff_base": live_merge_base(wt)}
        )
        path = write_ledger(wt, pinned)
        before = path.read_text(encoding="utf-8")
        saves: list[object] = []
        real = codex_clean_confirm.save_ledger

        def _counting(path: Path, ledger: ConvergenceLedger) -> None:
            saves.append(path)
            real(path, ledger)

        monkeypatch.setattr("cw.codex_clean_confirm.save_ledger", _counting)
        monkeypatch.setattr("cw.codex_clean_ledger.save_ledger", _counting)

        _resume(wt, _client(wt), RoleAwareClaudeRunner(_timeout_role))

        assert saves == []
        assert path.read_text(encoding="utf-8") == before

    def test_a_foreign_backend_ledger_is_never_rewritten(self, wt: Path) -> None:
        foreign = fresh_ledger(
            loop_backend="claude-native", fork_point=live_merge_base(wt)
        )
        foreign, _ = record(
            foreign, round_finding(), sha=live_merge_base(wt), backend="claude-native"
        )
        path = write_ledger(wt, foreign)
        before = path.read_text(encoding="utf-8")

        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))

        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert path.read_text(encoding="utf-8") == before

    def test_a_corrupted_pin_parks_before_the_confirm_starts(
        self,
        wt: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))

        def _corrupt(gate: _Gate, ledger: ConvergenceLedger) -> ConvergenceLedger:
            corrupted = ledger.model_copy(update={"diff_base": "not-a-commit"})
            gate.ledger = corrupted
            return corrupted

        monkeypatch.setattr("cw.codex_clean_confirm._pinned", _corrupt)
        runner = RoleAwareClaudeRunner(_clean_role)

        with caplog.at_level("INFO", logger="cw.codex_clean_confirm"):
            outcome = _resume(wt, _client(wt), runner)

        assert outcome is not None
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert blocker.retry_eligible is True
        assert "is not a commit" in blocker.details
        assert runner.roles == []
        assert not any(
            "clean-mode confirm starting" in r.getMessage() for r in caplog.records
        )
        assert load_executor_blocked_markers() == {}
        ledger = _ledger(wt)
        assert ledger.confirm_failures == []
        assert ledger.status == "awaiting_confirm"


class TestParkFinalizationFailure:
    """A failure inside ``_finish`` must not escape the bookkeeping handler."""

    @staticmethod
    def _fail_first_finish(monkeypatch: pytest.MonkeyPatch) -> list[int]:
        real = codex_clean_confirm._finish
        calls: list[int] = []

        def _finish(*args: object, **kwargs: object) -> AutoDevResult:
            calls.append(1)
            if len(calls) == 1:
                msg = "friction could not be merged"
                raise ValueError(msg)
            return real(*args, **kwargs)

        monkeypatch.setattr("cw.codex_clean_confirm._finish", _finish)
        return calls

    def test_the_loop_path_falls_back_to_the_bare_park(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._fail_first_finish(monkeypatch)
        codex = _codex(wt, sha=live_merge_base(wt))
        outcome = _apply(
            wt, _client(wt), RoleAwareClaudeRunner(_clean_role), codex=codex
        )
        assert calls == [1]
        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert blocker.retry_eligible is True
        assert outcome.verdict is codex[1]
        assert outcome.reviewer_label == CODEX_REVIEWER_LABEL
        assert outcome.fix_loop_footer is True
        assert outcome.result.review.convergence_mode == "clean"
        assert outcome.result.review.converged is False

    def test_the_resume_path_falls_back_to_the_bare_park(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_ledger(wt, _awaiting_at(wt, _head(wt)))

        def _fail_save(*_args: object, **_kwargs: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.codex_clean_ledger.save_ledger", _fail_save)
        self._fail_first_finish(monkeypatch)
        outcome = _resume(wt, _client(wt), RoleAwareClaudeRunner(_clean_role))
        assert outcome is not None
        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
        assert outcome.verdict is None
        assert outcome.reviewer_label == "Claude"
        assert outcome.fix_loop_footer is False
        assert outcome.result.review.convergence_mode == "clean"
        assert outcome.result.review.converged is False


def test_both_new_reasons_are_registered() -> None:
    assert CODEX_CONVERGENCE_LEDGER_ERROR in KNOWN_BLOCKER_REASONS
    assert CODEX_REVIEW_WORKTREE_MUTATED in KNOWN_BLOCKER_REASONS


def test_a_long_failure_detail_is_capped_to_one_line() -> None:
    capped = one_line("word\n" * 200)
    assert "\n" not in capped
    assert capped.endswith("...")
    assert len(capped) == 303
    assert one_line("a\n  b", limit=3) == "a b"
    assert one_line("abcdef", limit=3) == "abc..."


def test_an_undecided_must_fix_is_recorded_as_a_fix() -> None:
    verdict = consolidated_verdict(accepted=[("MUST_FIX", "undecided")])
    dropped = stamp_dispositions(verdict, {"undecided": ("dropped", "")})
    (item,) = dropped.accepted
    assert decided_finding(item, CONFIRM_DEFER_RATIONALE).disposition == "fixed"


def test_a_should_fix_defer_rationale_names_the_round_that_raised_it() -> None:
    """#2816: confirm rounds keep their wording; loop rounds pass their own."""
    verdict = consolidated_verdict(accepted=[("SHOULD_FIX", "style")])
    (item,) = verdict.accepted

    assert decided_finding(item, CONFIRM_DEFER_RATIONALE).disposition_detail == (
        "SHOULD_FIX from the Claude confirm round; non-gating on the codex lane"
    )
    assert decided_finding(item, LOOP_DEFER_RATIONALE).disposition_detail == (
        "SHOULD_FIX from the codex loop review; non-gating on the codex lane"
    )


@pytest.mark.parametrize("reason", ["oscillation", "no_progress", "max_cycles"])
def test_stop_details_is_the_stopped_outcome_text(reason: str) -> None:
    """#2816: the extracted text the loop recorder parks with, unchanged."""
    ledger = stopped_ledger(reason, sha="sha-stop")
    summary = stop_summary(ledger)
    assert summary is not None

    assert stop_details(ledger) == (
        f"convergence ledger stopped ({reason}); release: {summary['release_hint']}"
    )


def test_stop_details_on_an_open_ledger_falls_back_to_the_stop_reason() -> None:
    expected = "convergence ledger stopped (None); release: "
    assert stop_details(fresh_ledger()) == expected


def test_a_codex_lane_confirm_must_fix_continues_on_its_non_engine_ledger() -> None:
    # #3042 pin: the codex gate records its loop rounds with engine=False, so
    # the engine-confirm router never parks this lane's Claude confirm.
    ledger, loop = record(
        fresh_ledger(confirm="claude", loop_backend="codex"),
        sha="sha-codex",
        backend="codex",
    )
    assert loop.decision == "confirm_required"
    assert ledger.rounds[-1].engine is False
    updated, report = record(
        ledger, round_finding("MUST_FIX"), sha="sha-codex", kind="confirm"
    )
    assert report.decision == "continue"
    assert updated.fix_cycles_used == ledger.fix_cycles_used + 1


# ---------------------------------------------------------------------------
# A confirm round after a repo review engine pass (#3216, RFC 0018 A4)
# ---------------------------------------------------------------------------

_COVERAGE_RULE = "coverage.untested-branch"
_ACCEPTANCE_RULE = "acceptance.ac-1"
_CONFIRM_EVENT = OrchestratorEventType.REVIEW_CONFIRM_ESCALATED


def _engine_codex(wt: Path) -> tuple[AutoDevResult, ReviewVerdict]:
    """A clean codex result whose verdict ran the repo review engine alone."""
    result, verdict = synthesize_codex_review_result(
        task=_task(),
        worktree=wt,
        documents=[_make_reviewer_doc(reviewer_role=ENGINE_ROLE)],
        failures=[],
        diff=_make_diff("x = 1", files={"feature.py": [1]}),
        reviewed_sha=_head(wt),
        session_id="s-codex",
        default_branch="main",
        fix_loop_enabled=True,
    )
    assert result.blocker is None
    assert verdict is not None
    assert {r.reviewer_role for r in verdict.agents_run} == {ENGINE_ROLE}
    return result, verdict


def _rule_role(
    severity: str, summary: str, rule_id: str | None
) -> Callable[[str], ClaudeRunResult]:
    """A confirm reviewer whose only finding is *severity* on *rule_id*."""

    def _respond(role: str) -> ClaudeRunResult:
        finding = _finding(severity, summary)
        if rule_id is not None:
            finding["rule_id"] = rule_id
        return ClaudeRunResult(
            0, review_envelope(_doc_json(role=role, findings=[finding])), ""
        )

    return _respond


def _confirm_events() -> list[OrchestratorEvent]:
    return list(read_events(consumer="test-3216-clean", event_types=[_CONFIRM_EVENT]))


def _decided_round_verdict(wt: Path, round_number: int) -> ReviewVerdict:
    verdict = load_round_verdict(wt / LEDGER_RELATIVE_PATH, round_number)
    assert verdict is not None
    return verdict


class TestEngineConfirmBackends:
    """The confirm backends after an engine pass: claude, codex and none."""

    def test_the_loop_round_is_recorded_as_an_engine_round(self, wt: Path) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)

        outcome = _apply(wt, _client(wt), runner, codex=_engine_codex(wt))

        assert outcome.result.review.converged is True
        loop, confirm = _ledger(wt).rounds
        assert (loop.kind, loop.engine) == ("loop", True)
        assert (confirm.kind, confirm.engine) == ("confirm", False)

    def test_the_claude_confirm_runs_by_default_and_converges_when_clean(
        self, wt: Path
    ) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)

        outcome = _apply(wt, _client(wt), runner, codex=_engine_codex(wt))

        assert runner.roles
        assert outcome.result.blocker is None
        assert outcome.result.review.confirm_backend == "claude"
        ledger = _ledger(wt)
        assert ledger.status == "converged"
        assert _confirm_events() == []

    @pytest.mark.parametrize("confirm", ["none", "codex"])
    def test_no_independent_confirm_converges_on_the_engine_round(
        self, wt: Path, confirm: ConfirmBackend
    ) -> None:
        runner = RoleAwareClaudeRunner(_clean_role)

        outcome = _apply(
            wt, _client(wt, confirm=confirm), runner, codex=_engine_codex(wt)
        )

        assert runner.roles == []
        assert outcome.result.blocker is None
        assert outcome.result.review.converged is True
        (loop,) = _ledger(wt).rounds
        assert loop.engine is True
        assert _confirm_events() == []


class TestEngineConfirmOutcomes:
    def test_a_plain_should_fix_is_deferred_and_filed(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        filed: list[list[tuple[str, str, str]]] = []

        def _spy(**kwargs: Any) -> None:
            filed.append(
                [(f.summary, f.outcome, f.rationale) for f in kwargs["findings"]]
            )

        monkeypatch.setattr("cw.codex_clean_confirm.file_codex_deferrals", _spy)
        runner = RoleAwareClaudeRunner(_only_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY))

        outcome = _apply(wt, _client(wt), runner, codex=_engine_codex(wt))

        assert outcome.result.blocker is None
        assert outcome.result.review.converged is True
        assert filed == [
            [(_SHOULD_FIX_SUMMARY, "defer", CONFIRM_ENGINE_DEFER_RATIONALE)]
        ]
        ledger = _ledger(wt)
        assert ledger.status == "converged"
        assert [e.outcome for e in ledger.settled] == ["defer"]
        assert ledger.settled[0].rationale == CONFIRM_ENGINE_DEFER_RATIONALE
        assert _confirm_events() == []

    def test_a_new_must_fix_parks_as_review_confirm_must_fix(self, wt: Path) -> None:
        outcome = _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_only_role("MUST_FIX", _MUST_FIX_SUMMARY)),
            codex=_engine_codex(wt),
        )

        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == REVIEW_CONFIRM_MUST_FIX_BLOCKER_REASON
        assert blocker.reason != CODEX_MUST_FIX_FINDINGS
        assert blocker.retry_eligible is False
        assert blocker.details.startswith(
            CLAUDE_BACKEND_DETAILS_PREFIX + "## Claude Review Verdict"
        )
        assert "convergence ledger stopped (confirm_must_fix); release:" in (
            blocker.details
        )
        assert outcome.result.review.converged is False
        assert outcome.reviewer_label == "Claude"
        ledger = _ledger(wt)
        assert ledger.status == "stopped"
        assert ledger.stop_reason == "confirm_must_fix"
        (event,) = _confirm_events()
        assert event.correlation_id == "T-1"
        assert event.payload["ticket_id"] == "T-1"
        assert event.payload["client"] == "test"

    @pytest.mark.parametrize("rule", [_COVERAGE_RULE, _ACCEPTANCE_RULE])
    def test_a_never_deferrable_should_fix_parks_the_same_way(
        self, wt: Path, rule: str
    ) -> None:
        outcome = _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_rule_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY, rule)),
            codex=_engine_codex(wt),
        )

        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == REVIEW_CONFIRM_MUST_FIX_BLOCKER_REASON
        assert blocker.retry_eligible is False
        assert _ledger(wt).stop_reason == "confirm_must_fix"
        (persisted,) = _decided_round_verdict(wt, 2).accepted
        assert persisted.disposition == "operator_actionable"
        assert len(_confirm_events()) == 1

    def test_the_park_does_not_re_enter_the_fix_loop(self, wt: Path) -> None:
        outcome = _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_only_role("MUST_FIX", _MUST_FIX_SUMMARY)),
            codex=_engine_codex(wt),
        )
        assert outcome.reviewer_label == "Claude"

        with patch("cw.codex_confirm_feedback.load_ledger") as load_mock:
            feedback = reenter_feedback(
                outcome,
                task=_task(),
                worktree=wt,
                client=_client(wt),
                fix_loop_enabled=True,
                after_round=0,
                deadline=None,
            )

        assert feedback is None
        load_mock.assert_not_called()

    def test_a_resumed_engine_confirm_parks_the_same_way(self, wt: Path) -> None:
        """The resume path records through the same round writer."""
        _apply(
            wt,
            _client(wt, confirm="claude"),
            RoleAwareClaudeRunner(_error_role),
            codex=_engine_codex(wt),
        )
        assert _ledger(wt).status == "awaiting_confirm"

        outcome = _resume(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_only_role("MUST_FIX", _MUST_FIX_SUMMARY)),
        )

        assert outcome is not None
        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == REVIEW_CONFIRM_MUST_FIX_BLOCKER_REASON
        assert len(_confirm_events()) == 1


class TestPersistedConfirmVerdict:
    """S6: after an engine pass the round verdict file is the decided verdict."""

    @staticmethod
    def _claude_verdict(monkeypatch: pytest.MonkeyPatch) -> list[ReviewVerdict]:
        """Capture the raw Claude verdict handed to ``decide_confirm_verdict``."""
        seen: list[ReviewVerdict] = []
        real = codex_clean_confirm.decide_confirm_verdict

        def _spy(
            verdict: ReviewVerdict, ledger: ConvergenceLedger, rationale: str
        ) -> ReviewVerdict:
            seen.append(verdict)
            return real(verdict, ledger, rationale)

        monkeypatch.setattr("cw.codex_clean_confirm.decide_confirm_verdict", _spy)
        return seen

    def test_the_engine_confirm_persists_the_decided_verdict(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._claude_verdict(monkeypatch)

        _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_only_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY)),
            codex=_engine_codex(wt),
        )

        (claude,) = seen
        persisted = _decided_round_verdict(wt, 2)
        (item,) = persisted.accepted
        assert item.disposition == "deferred"
        assert item.disposition_detail == CONFIRM_ENGINE_DEFER_RATIONALE
        assert persisted != claude
        assert claude.accepted[0].disposition_detail != CONFIRM_ENGINE_DEFER_RATIONALE

    def test_the_parked_engine_confirm_persists_the_park_stamped_verdict(
        self, wt: Path
    ) -> None:
        _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(
                _rule_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY, _COVERAGE_RULE)
            ),
            codex=_engine_codex(wt),
        )

        last = _ledger(wt).rounds[-1]
        persisted = load_bound_round_verdict(
            wt / LEDGER_RELATIVE_PATH, last.round, last.verdict_sha256
        )
        assert persisted is not None
        assert persisted.must_fix == []
        (item,) = persisted.accepted
        assert item.disposition == "operator_actionable"
        assert item.disposition_detail == CONFIRM_ENGINE_PARK_RATIONALE

    def test_a_non_engine_confirm_still_persists_the_claude_verdict(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._claude_verdict(monkeypatch)

        _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_only_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY)),
        )

        (claude,) = seen
        assert _decided_round_verdict(wt, 2) == claude
        assert _ledger(wt).rounds[0].engine is False


class TestNonEngineConfirmUnchanged:
    def test_a_must_fix_still_parks_as_codex_must_fix_findings(self, wt: Path) -> None:
        outcome = _apply(wt, _client(wt), RoleAwareClaudeRunner(_must_fix_role))

        blocker = outcome.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert blocker.retry_eligible is not False
        assert _ledger(wt).status == "in_progress"
        assert _confirm_events() == []


def _engine_codex_with(
    wt: Path, *findings: Finding
) -> tuple[AutoDevResult, ReviewVerdict]:
    """A clean codex result whose engine roster carries *findings* (#3636)."""
    result, verdict = synthesize_codex_review_result(
        task=_task(),
        worktree=wt,
        documents=[_make_reviewer_doc(*findings, reviewer_role=ENGINE_ROLE)],
        failures=[],
        diff=_make_diff("x = 1", files={"feature.py": [1]}),
        reviewed_sha=_head(wt),
        session_id="s-codex",
        default_branch="main",
        fix_loop_enabled=True,
    )
    assert result.blocker is None
    assert verdict is not None
    return result, verdict


def _engine_should_fix(summary: str, fingerprint: str, rule_id: str) -> Finding:
    return _make_finding(
        severity="SHOULD_FIX",
        summary=summary,
        source="engine",
        fingerprint=fingerprint,
        rule_id=rule_id,
    )


_SETTLE_LOGGER = "cw.dev_queue.review_engine_defers"


class TestEngineDeferSettlement:
    """Seam B (#3636): a fully deferrable final engine pass settles and records."""

    def test_positive_path_settles_records_and_files_the_defers(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        filed: list[list[str]] = []

        def _spy(**kwargs: Any) -> None:
            loop = [
                f for f in kwargs["findings"] if f.rationale == LOOP_DEFER_RATIONALE
            ]
            if loop:
                filed.append([f.fingerprint or "" for f in loop])

        monkeypatch.setattr("cw.codex_clean_ledger.file_codex_deferrals", _spy)
        _seed_review_row(_task().ticket_id, "test", status=QueueItemStatus.RUNNING)
        codex = _engine_codex_with(
            wt,
            _engine_should_fix("naming a", "fp-a", "style.naming"),
            _engine_should_fix("naming b", "fp-b", "style.naming"),
        )
        runner = RoleAwareClaudeRunner(_only_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY))

        outcome = _apply(wt, _client(wt), runner, codex=codex)

        assert outcome.result.blocker is None
        assert filed == [["fp-a", "fp-b"]]
        ledger = _ledger(wt)
        loop_defers = [e for e in ledger.settled if e.rationale == LOOP_DEFER_RATIONALE]
        assert len(loop_defers) == 2
        row = next(
            t for t in load_dev_queue().tasks if t.ticket_id == _task().ticket_id
        )
        settlements = row.review_engine_settlements
        assert [(s.head_sha, s.fingerprints) for s in settlements] == [
            (_head(wt), ["fp-a", "fp-b"])
        ]

    def test_a_coverage_finding_records_no_settlement(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        filed: list[object] = []
        for module in ("codex_clean_confirm", "codex_clean_ledger"):
            monkeypatch.setattr(
                f"cw.{module}.file_codex_deferrals",
                lambda **kwargs: filed.append(
                    [
                        f
                        for f in kwargs["findings"]
                        if f.rationale == LOOP_DEFER_RATIONALE
                    ]
                ),
            )
        _seed_review_row(_task().ticket_id, "test", status=QueueItemStatus.RUNNING)
        codex = _engine_codex_with(
            wt, _engine_should_fix("cover it", "fp-c", "coverage.untested-branch")
        )

        _apply(
            wt,
            _client(wt),
            RoleAwareClaudeRunner(_only_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY)),
            codex=codex,
        )

        assert filed == [[]]
        assert not [
            e for e in _ledger(wt).settled if e.rationale == LOOP_DEFER_RATIONALE
        ]
        rows = [t for t in load_dev_queue().tasks if t.ticket_id == _task().ticket_id]
        assert rows[0].review_engine_settlements == []

    def test_no_row_warns_and_the_lane_still_converges(
        self, wt: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        codex = _engine_codex_with(
            wt, _engine_should_fix("naming a", "fp-a", "style.naming")
        )

        with caplog.at_level(
            logging.WARNING, logger="cw.dev_queue.review_engine_defers"
        ):
            outcome = _apply(
                wt,
                _client(wt),
                RoleAwareClaudeRunner(_only_role("SHOULD_FIX", _SHOULD_FIX_SUMMARY)),
                codex=codex,
            )

        assert outcome.result.blocker is None
        assert outcome.result.review.converged is True
        settle = [r for r in caplog.records if r.name == _SETTLE_LOGGER]
        assert len(settle) == 1
