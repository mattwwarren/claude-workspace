"""One ``claude -p`` review session per round (#4702): the call and its outcomes.

Drives ``cw.claude_review.run_claude_review`` with a ``SessionRound`` over a real
git worktree. The commands that launch it are
``tests/test_cli_review_confirm_session.py``; the codex-lane gate is
``tests/test_codex_clean_confirm_session.py``.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

from cw.bindings_block import bindings_block_for
from cw.claude_review import (
    ClaudeReviewRound,
    ClaudeRunResult,
    WorktreeMutation,
    run_claude_review,
    run_claude_session,
)
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import SessionRound, _prepare_review_pass
from cw.codex_review._session_prompt import FINDINGS_PATH, ROLE_PROMPT_DIR
from cw.codex_review._session_round import SNAPSHOT_NOT_REFRESHED
from cw.exceptions import CwError
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.models import ClientConfig, Stage
from cw.models.bindings import Harness
from cw.read_only_guard import SNAPSHOT_FAILED, TurnOwner
from cw.read_only_guard import _verify as guard_verify
from cw.ticket_snapshot import StdinDocument, append_pending
from tests._claude_review_helpers import (
    error_envelope,
    review_envelope,
    usage_envelope,
)
from tests._codex_review_helpers import _finding_payload, _task, exclude_cw_dir
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.session_round import (
    POSTING,
    SKILL,
    SessionClaudeRunner,
    prompt_roles,
    prompt_sha,
    put_skill,
    replace_during_read,
    session_doc,
    turn_output,
)
from tests._shared.session_seeding import _make_ticket_task
from tests._ticket_view_helpers import seed_queue

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.claude_review import ClaudeRolesOutcome

_SID = "confirm-T-1"
_LOGGER = "cw.claude_review._session"
_CODE = "Code Quality Reviewer"


@pytest.fixture
def wt(make_worktree_with_change: Callable[..., Path]) -> Path:
    path = make_worktree_with_change(
        "wt-claude-session", filename="new.py", content="def broken():\n"
    )
    exclude_cw_dir(path)
    return path


def _spec(client: ClientConfig | None, wt: Path) -> SessionRound:
    client = client or ClientConfig(
        name="test", workspace_path=wt, default_branch="main"
    )
    return SessionRound(client, _task(), TurnLog())


def _workspace(tmp_path: Path, tracker: str) -> ClientConfig:
    root = tmp_path / f"ws-{tracker}"
    root.mkdir()
    _write_tracker_config(root, tracker)
    return ClientConfig(name="test", workspace_path=root, default_branch="main")


def _session(
    wt: Path,
    runner: SessionClaudeRunner,
    *,
    spec: SessionRound | None = None,
    budget: int | None = None,
) -> ClaudeRolesOutcome:
    prepared = _prepare_review_pass(
        _task(), wt, "main", config_branch="main", backend="claude", session_round=True
    )
    return run_claude_session(
        prepared,
        session_round=spec or _spec(None, wt),
        runner=runner,
        worktree=wt,
        model=None,
        wall_clock_budget_seconds=budget,
        session_id=_SID,
        owner=TurnOwner.for_task(_task()),
        reviewer_label="Claude",
    )


def _review(
    wt: Path, runner: SessionClaudeRunner, spec: SessionRound, **kwargs: Any
) -> ClaudeReviewRound:
    return run_claude_review(
        runner=runner,
        task=_task(),
        worktree=wt,
        default_branch="main",
        base_branch="main",
        base_ref=None,
        model=None,
        wall_clock_budget_seconds=None,
        session_id=_SID,
        session_round=spec,
        **kwargs,
    )


def _bundles() -> list[str]:
    root = diagnostics_bundle_dir(_SID)
    return sorted(
        path.name
        for path in root.glob("claude-review-session-*.json")
        if not path.name.endswith("-document.json")
    )


def _stray(worktree: Path) -> None:
    (worktree / "stray.py").write_text("stray = 1\n", encoding="utf-8")


@pytest.mark.parametrize("swap", [False, True])
def test_bad_skill_blocks_before_launch(
    wt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: bool
) -> None:
    runner, spec = SessionClaudeRunner(), _spec(None, wt)
    if swap:
        fired = replace_during_read(monkeypatch, tmp_path)
    else:
        directory = wt / ".claude/skills" / SKILL
        put_skill(directory, "local")
        (directory / POSTING).unlink()
    skipped = _session(wt, runner, budget=0)
    assert {f.reason for f in skipped.failures} == {"budget_exhausted"}
    result = _session(wt, runner, spec=spec)
    assert not result.documents
    assert not runner.argvs
    assert not spec.posts.ids
    assert not spec.posts.failures
    assert not (wt / ROLE_PROMPT_DIR).exists()
    assert not spec.ticket_errors
    assert not spec.process_failures
    assert {f.reason for f in result.failures} == {"codex_review_unparseable"}
    detail = result.failures[0].detail
    assert "session never started" in detail
    if swap:
        assert fired == ["."]
        assert "installed" in detail
        assert "changed during loading" in detail
        _session(wt, runner)
        assert runner.stdins[0].count("NEW") == 2
    else:
        assert "worktree" in detail
        assert POSTING in detail
        review = _review(wt, runner, spec)
        assert not runner.argvs
        assert not review.backend_down
        assert review.verdict is None
        assert review.result.blocker
        assert POSTING in review.result.blocker.details


class TestTheCall:
    def test_every_role_answers_in_roster_order(self, wt: Path) -> None:
        runner = SessionClaudeRunner()

        outcome = _session(wt, runner)

        (stdin,) = runner.stdins
        files = prompt_roles(stdin)
        assert [d.reviewer_role for d in outcome.documents] == list(files)
        assert outcome.failures == []
        assert outcome.metrics_by_role == {}
        assert outcome.mutation is None
        assert len(files) > 1

    def test_documents_come_back_in_roster_order(self, wt: Path) -> None:
        first = SessionClaudeRunner()
        _session(wt, first)
        (stdin,) = first.stdins
        roster = list(prompt_roles(stdin))
        answer = turn_output(
            prompt_sha(stdin), [session_doc(role) for role in reversed(roster)]
        )
        raw = ClaudeRunResult(0, review_envelope(answer), "")

        outcome = _session(wt, SessionClaudeRunner(raw_result=raw))

        assert [d.reviewer_role for d in outcome.documents] == roster

    def test_the_role_files_are_for_claude_subagents(self, wt: Path) -> None:
        _session(wt, SessionClaudeRunner())

        for path in (wt / ROLE_PROMPT_DIR).iterdir():
            text = path.read_text(encoding="utf-8")
            assert "final message to the session that spawned you" in text
            assert "--json-schema" not in text

    @pytest.mark.parametrize("tracker", ["github-issues", "linear"])
    def test_the_prompt_ends_with_the_claude_bindings(
        self, wt: Path, tmp_path: Path, tracker: str
    ) -> None:
        client = _workspace(tmp_path, tracker)
        runner = SessionClaudeRunner()

        _session(wt, runner, spec=_spec(client, wt))

        block = bindings_block_for(
            client, Harness.CLAUDE_NATIVE, "T-1", stage=Stage.REVIEW
        )
        (stdin,) = runner.stdins
        assert stdin.rstrip().endswith(block.rstrip())
        assert "## Claude reviewer findings" in stdin
        github = tracker == "github-issues"
        assert ("gh issue comment" in stdin) is github

    def test_a_stale_findings_file_is_gone_before_the_call(self, wt: Path) -> None:
        path = wt / FINDINGS_PATH
        path.parent.mkdir(exist_ok=True)
        path.write_text("stale", encoding="utf-8")
        seen: list[bool] = []

        _session(
            wt, SessionClaudeRunner(side_effect=lambda _wt: seen.append(path.exists()))
        )

        assert seen == [False]
        assert json.loads(path.read_text(encoding="utf-8"))["documents"]

    def test_role_files_are_not_the_reviewers_write(self, wt: Path) -> None:
        """They are written before the guard looks, so a quiet call is accepted."""
        exclude = wt / ".git" / "info" / "exclude"
        exclude.write_text(".cw/review-findings.json\n", encoding="utf-8")

        outcome = _session(wt, SessionClaudeRunner())

        assert outcome.mutation is None
        assert outcome.failures == []

    def test_an_exhausted_budget_launches_nothing(self, wt: Path) -> None:
        runner = SessionClaudeRunner()

        outcome = _session(wt, runner, budget=0)

        assert runner.stdins == []
        assert outcome.documents == []
        assert len(outcome.failures) > 1
        assert {f.reason for f in outcome.failures} == {"budget_exhausted"}

    def test_the_budget_is_the_calls_timeout(self, wt: Path) -> None:
        runner = SessionClaudeRunner()

        _session(wt, runner, budget=600)

        (timeout,) = runner.timeouts
        assert timeout is not None
        assert 0 < timeout <= 600

    def test_the_call_is_logged(
        self, wt: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=_LOGGER):
            _session(wt, SessionClaudeRunner({_CODE: None}))

        (line,) = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert "claude review session turn ticket=T-1" in line
        assert f"failed=['{_CODE}']" in line
        assert "total_cost_usd=0.03668" in line
        assert "input_tokens=16184" in line
        assert "output_tokens=331" in line

    def test_an_answer_without_usage_is_a_warning(
        self, wt: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _drop(envelope: dict[str, object]) -> None:
            del envelope["usage"]

        raw = ClaudeRunResult(0, usage_envelope(_drop), "")
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            _session(wt, SessionClaudeRunner(raw_result=raw))
        assert "usage absent" in caplog.text

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            _session(wt, SessionClaudeRunner())
            _session(wt, SessionClaudeRunner(raw_result=ClaudeRunResult(0, "", "")))
        assert "usage absent" not in caplog.text


class TestGuard:
    def test_an_unreadable_before_state_launches_nothing(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _broken(*_args: object, **_kwargs: object) -> object:
            msg = "git status failed"
            raise CwError(msg)

        prepared_runner = SessionClaudeRunner()
        spec = _spec(None, wt)
        monkeypatch.setattr(guard_verify, "take_snapshot", _broken)

        round_ = _review(wt, prepared_runner, spec)

        assert prepared_runner.stdins == []
        assert round_.backend_down is False
        assert round_.verdict is None
        assert round_.result.blocker is not None
        assert round_.result.blocker.reason == "codex_error"
        assert spec.posts.friction == []

        outcome = _session(wt, prepared_runner)
        assert {(f.reason, f.detail) for f in outcome.failures} == {
            ("codex_error", SNAPSHOT_FAILED)
        }

    def test_a_write_is_refused_and_its_posts_are_kept(self, wt: Path) -> None:
        spec = _spec(None, wt)
        lost = _finding_payload(file="new.py", line_start=1, line_end=1)
        runner = SessionClaudeRunner(
            {_CODE: session_doc(_CODE, lost)},
            posted=("IC_7",),
            post_failure="second part refused",
            side_effect=_stray,
        )

        outcome = _session(wt, runner, spec=spec)

        assert isinstance(outcome.mutation, WorktreeMutation)
        assert outcome.mutation.role == "claude-review-session"
        assert outcome.mutation.reason == "codex_review_worktree_mutated"
        assert outcome.documents == []
        assert {f.reason for f in outcome.failures} == {"codex_review_worktree_mutated"}
        assert len(outcome.failures) > 1
        assert spec.posts.ids == ["IC_7"]
        assert spec.posts.failures == ["second part refused"]
        discarded = {f.role: f.discarded_finding_count for f in outcome.failures}
        assert discarded[_CODE] == 1
        assert not (wt / "stray.py").exists()

    def test_a_write_by_a_call_that_raised_is_still_a_refusal(self, wt: Path) -> None:
        def _write_then_fail(worktree: Path) -> None:
            _stray(worktree)
            msg = "no such device"
            raise OSError(msg)

        spec = _spec(None, wt)

        outcome = _session(
            wt, SessionClaudeRunner(side_effect=_write_then_fail), spec=spec
        )

        assert outcome.mutation is not None
        assert spec.posts.ids == []


class TestFailures:
    def test_a_failed_call_leaves_one_bundle(self, wt: Path) -> None:
        runner = SessionClaudeRunner(raw_result=ClaudeRunResult(1, "", "boom"))

        round_ = _review(wt, runner, _spec(None, wt))

        assert round_.backend_down is True
        (bundle,) = _bundles()
        assert "nonzero_exit" in bundle

    def test_a_clean_call_leaves_none(self, wt: Path) -> None:
        _session(wt, SessionClaudeRunner())

        assert _bundles() == []

    @pytest.mark.parametrize(
        ("raw", "category"),
        [
            (ClaudeRunResult(0, "", ""), "empty_output"),
            (ClaudeRunResult(0, "not json", ""), "invalid_json"),
            (ClaudeRunResult(0, error_envelope(), ""), "runtime_error"),
        ],
    )
    def test_the_bundle_names_the_envelopes_own_failure(
        self, wt: Path, raw: ClaudeRunResult, category: str
    ) -> None:
        _session(wt, SessionClaudeRunner(raw_result=raw))

        (bundle,) = _bundles()
        assert category in bundle

    def test_a_failed_calls_reported_ids_are_kept(self, wt: Path) -> None:
        spec = _spec(None, wt)

        round_ = _review(wt, SessionClaudeRunner(posted=("IC_7",), returncode=1), spec)

        assert round_.backend_down is True
        assert spec.posts.ids == ["IC_7"]

    def test_the_ticket_is_ingested_when_the_call_raises(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ingested: list[object] = []
        monkeypatch.setattr(
            f"{_LOGGER}.ingest_pending",
            lambda worktree, **kwargs: ingested.append((worktree, kwargs)),
        )

        def _raise(_worktree: Path) -> None:
            msg = "no such device"
            raise OSError(msg)

        spec = _spec(None, wt)
        with pytest.raises(OSError, match="no such device"):
            _session(wt, SessionClaudeRunner(side_effect=_raise), spec=spec)

        assert ingested == [
            (wt, {"client": spec.client, "ticket_id": "T-1", "allow_fetch": True})
        ]

    def test_reviewers_that_all_failed_are_not_an_outage(self, wt: Path) -> None:
        runner = SessionClaudeRunner()
        _session(wt, runner)
        roles = prompt_roles(runner.stdins[0])
        failed = {
            role: session_doc(role, status="failed", detail="no file") for role in roles
        }

        round_ = _review(wt, SessionClaudeRunner(failed), _spec(None, wt))

        assert round_.verdict is None
        assert round_.backend_down is False


class TestTicket:
    def test_the_round_prepares_subagent_prompts(self, wt: Path) -> None:
        runner = SessionClaudeRunner()

        _review(wt, runner, _spec(None, wt))

        files = prompt_roles(runner.stdins[0])
        assert "Product Manager Reviewer" in files
        for path in files.values():
            text = (wt / path).read_text(encoding="utf-8")
            assert "final message to the session that spawned you" in text

    @pytest.mark.parametrize("submitted", [False, True])
    def test_a_round_off_github_says_when_no_snapshot_came(
        self, wt: Path, tmp_path: Path, submitted: bool
    ) -> None:
        spec = _spec(_workspace(tmp_path, "linear"), wt)

        def _submit(worktree: Path) -> None:
            append_pending(
                worktree,
                client="test",
                ticket_id="T-1",
                session_id="sess-1",
                document=StdinDocument(title="Title", body="Body"),
            )

        seed_queue([_make_ticket_task(ticket_id="T-1", client="test")])
        _session(
            wt,
            SessionClaudeRunner(side_effect=_submit if submitted else None),
            spec=spec,
        )

        assert spec.posts.friction == ([] if submitted else [SNAPSHOT_NOT_REFRESHED])

    def test_an_unreadable_ticket_is_a_verdictless_block(self, wt: Path) -> None:
        finding = _finding_payload(file="new.py", line_start=1, line_end=1)
        runner = SessionClaudeRunner(
            {_CODE: session_doc(_CODE, finding)}, ticket_read_error="linear: 401"
        )

        round_ = _review(wt, runner, _spec(None, wt))

        assert round_.verdict is None
        assert round_.backend_down is False
        blocker = round_.result.blocker
        assert blocker is not None
        assert blocker.reason == "plan_missing_context"
        assert blocker.retry_eligible is False
        assert blocker.details.startswith("backend=claude; ")
        assert "linear: 401" in blocker.details

    def test_an_earlier_passes_failure_does_not_stop_this_one(self, wt: Path) -> None:
        spec = _spec(None, wt)
        spec.ticket_errors.append("the review session could not read the ticket: old")
        spec.process_failures.append("codex_error")

        round_ = _review(wt, SessionClaudeRunner(), spec)

        assert round_.result.blocker is None
        assert round_.verdict is not None
        assert spec.posts.ids == ["IC_1"]
