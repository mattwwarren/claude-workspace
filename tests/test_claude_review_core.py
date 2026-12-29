"""Tests for ``cw.claude_review.core.run_claude_review`` (#2791).

A real feature-branch worktree, the real ``_prepare_review_pass`` and the real
synthesis; only the ``claude -p`` call is faked, answering each role with an
envelope built from ``tests/_claude_review_helpers``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from cw.claude_review import (
    CLAUDE_BACKEND_DETAILS_PREFIX,
    ClaudeRunResult,
    core,
    run_claude_review,
)
from cw.codex_review import (
    BACKEND_DOWN_REASONS,
    CODEX_ERROR,
    CODEX_MODEL_CAPACITY,
    CODEX_MUST_FIX_FINDINGS,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_REVIEW_WORKTREE_MUTATED,
    CODEX_USAGE_LIMIT,
)
from cw.codex_review._context._agent_spec import _REVIEWER_ROLE_AGENT_FILES
from cw.codex_review._context._prompt_text import _OUTPUT_INSTRUCTIONS_CLAUDE
from cw.gh import AGENT_COMMENT_MARKER
from cw.models import CONTEXT_JSON_RELATIVE_PATH
from cw.models.orchestrator_config.constants import TICKET_BODY_KEY, TICKET_TITLE_KEY
from cw.read_only_guard import SNAPSHOT_FAILED
from cw.review_findings import ReviewerRunFailure
from tests._claude_review_helpers import (
    RoleAwareClaudeRunner as _RoleAwareRunner,
)
from tests._claude_review_helpers import error_envelope, review_envelope
from tests._cli_review_helpers import _seed_review_row
from tests._codex_review_helpers import (
    _doc_json,
    _finding_payload,
    _seed_default_branch_config,
    _serve_comments,
    _task,
    _write,
)
from tests._shared.git_repos import git_in
from tests.test_codex_review_context import _disposition_ledger
from tests.test_review_convergence_docs import CONFIRM_PROMPT_PAYLOAD

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.claude_review import ClaudeReviewRound


def _clean(role: str) -> ClaudeRunResult:
    return ClaudeRunResult(
        returncode=0, stdout=review_envelope(_doc_json(role=role)), stderr=""
    )


def _must_fix(role: str) -> ClaudeRunResult:
    finding = _finding_payload(
        severity="MUST_FIX",
        file="mod.py",
        line_start=1,
        line_end=1,
        summary="broken function",
        evidence="def broken():",
    )
    return ClaudeRunResult(
        returncode=0,
        stdout=review_envelope(_doc_json(role=role, findings=[finding])),
        stderr="",
    )


def _backend_error(_role: str) -> ClaudeRunResult:
    return ClaudeRunResult(returncode=0, stdout=error_envelope(), stderr="")


def _timeout(_role: str) -> ClaudeRunResult:
    return ClaudeRunResult(returncode=-1, stdout="", stderr="", timed_out=True)


@pytest.fixture
def wt(make_git_repo: Callable[..., Path]) -> Path:
    repo = make_git_repo("claude-core")
    git_in(repo, "checkout", "-b", "feature")
    (repo / "mod.py").write_text("def broken():\n    pass\n", encoding="utf-8")
    git_in(repo, "add", "mod.py")
    git_in(repo, "commit", "-m", "add mod.py")
    return repo


_EXTRAS_PATH = ".claude/review-extras.md"
_EXTRAS_MARKER = "REVIEW-EXTRAS-MARKER-7f3a\n"


@pytest.fixture
def wt_with_config(make_git_repo: Callable[..., Path]) -> Path:
    """Like ``wt``, but the default branch (and ``origin/main``) holds the extras."""
    repo = make_git_repo("claude-core-config")
    _seed_default_branch_config(repo, {_EXTRAS_PATH: _EXTRAS_MARKER})
    git_in(repo, "checkout", "-b", "feature")
    (repo / "mod.py").write_text("def broken():\n    pass\n", encoding="utf-8")
    git_in(repo, "add", "mod.py")
    git_in(repo, "commit", "-m", "add mod.py")
    return repo


def _review(
    wt: Path,
    runner: _RoleAwareRunner,
    *,
    base_ref: str | None = None,
    budget: int | None = None,
    tolerated: frozenset[str] = frozenset(),
    recovery_refs: list[str] | None = None,
) -> ClaudeReviewRound:
    return run_claude_review(
        runner=runner,
        task=_task(),
        worktree=wt,
        default_branch="main",
        base_branch="main",
        base_ref=base_ref,
        model=None,
        wall_clock_budget_seconds=budget,
        session_id="confirm-T-1",
        tolerated=tolerated,
        recovery_refs=recovery_refs,
    )


class TestRunClaudeReview:
    def test_a_clean_round(self, wt: Path) -> None:
        runner = _RoleAwareRunner(_clean)
        round_ = _review(wt, runner)
        assert round_.backend_down is False
        assert round_.result.blocker is None
        assert round_.result.status == "stage_complete"
        assert round_.verdict is not None
        assert round_.verdict.reviewed_sha == git_in(wt, "rev-parse", "HEAD")
        assert runner.roles

    def test_every_run_record_carries_the_envelope_tokens_and_model(
        self, wt: Path
    ) -> None:
        """#3063: the metrics reach the persisted ``ReviewerRunRecord``s."""
        round_ = _review(wt, _RoleAwareRunner(_clean))

        assert round_.verdict is not None
        records = round_.verdict.agents_run
        assert records
        for record in records:
            assert record.input_tokens == 16184
            assert record.cached_input_tokens == 8040
            assert record.output_tokens == 331
            assert record.effective_model == "claude-sonnet-5-5"

    def test_must_fix_is_labeled_claude(self, wt: Path) -> None:
        round_ = _review(wt, _RoleAwareRunner(_must_fix))
        blocker = round_.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert blocker.details.startswith(
            CLAUDE_BACKEND_DETAILS_PREFIX + "## Claude Review Verdict"
        )
        assert "Codex Review Verdict" not in blocker.details
        assert round_.verdict is not None
        assert round_.verdict.blocking is True
        assert round_.backend_down is False

    def test_a_settle_only_on_the_row_suppresses_the_finding(self, wt: Path) -> None:
        """#4654: the claim-time task has no record; the pass re-reads the row."""
        _seed_review_row(
            "T-1",
            "test",
            ledger=_disposition_ledger(
                "mod.py",
                "broken function",
                reviewed_sha=git_in(wt, "rev-parse", "HEAD"),
            ),
        )

        round_ = _review(wt, _RoleAwareRunner(_must_fix))

        assert round_.verdict is not None
        assert round_.verdict.blocking is False
        assert {a.disposition for a in round_.verdict.accepted} == {"rejected"}
        assert round_.result.blocker is None

    def test_every_role_backend_error_is_backend_down(self, wt: Path) -> None:
        round_ = _review(wt, _RoleAwareRunner(_backend_error))
        assert round_.backend_down is True
        assert round_.verdict is None
        blocker = round_.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_REVIEW_UNPARSEABLE
        assert blocker.details.startswith(CLAUDE_BACKEND_DETAILS_PREFIX)

    def test_every_role_timing_out_is_not_backend_down(self, wt: Path) -> None:
        round_ = _review(wt, _RoleAwareRunner(_timeout))
        assert round_.backend_down is False
        assert round_.verdict is None
        assert round_.result.blocker is not None
        assert round_.result.blocker.retry_eligible is True

    def test_a_mixed_backend_error_and_timeout_round_is_not_backend_down(
        self, wt: Path
    ) -> None:
        answered: list[str] = []

        def _first_errors_rest_time_out(role: str) -> ClaudeRunResult:
            answered.append(role)
            return _backend_error(role) if len(answered) == 1 else _timeout(role)

        runner = _RoleAwareRunner(_first_errors_rest_time_out)
        round_ = _review(wt, runner)
        assert len(runner.roles) > 1
        assert round_.backend_down is False
        assert round_.verdict is None

    def test_the_backend_down_reason_set_is_the_three_backend_side_reasons(
        self,
    ) -> None:
        assert {CODEX_ERROR, CODEX_MODEL_CAPACITY, CODEX_USAGE_LIMIT} == (
            BACKEND_DOWN_REASONS
        )

    def test_an_exhausted_budget_is_not_backend_down(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.claude_review._roles.time.monotonic", lambda: 1_000_000.0
        )
        runner = _RoleAwareRunner(_clean)
        round_ = _review(wt, runner, budget=1)
        assert runner.roles == []
        assert round_.backend_down is False
        blocker = round_.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_REVIEW_UNPARSEABLE
        assert blocker.retry_eligible is True

    def test_role_prompts_carry_the_claude_output_instructions(self, wt: Path) -> None:
        """#2808: the Claude confirm is told about its own output channel and
        tools, never codex's ``-o`` file or sandbox. Only the ``## Output``
        tail is checked: the inlined agent-spec text is arbitrary."""
        runner = _RoleAwareRunner(_clean)
        _review(wt, runner)
        assert runner.prompts
        for prompt in runner.prompts:
            assert prompt.endswith(_OUTPUT_INSTRUCTIONS_CLAUDE)
            tail = prompt.rsplit("## Output", 1)[1]
            assert "`-o`" not in tail
            assert "sandbox" not in tail.lower()

    def test_base_ref_is_the_diff_base_and_default_branch_the_scope_base(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fork = git_in(wt, "rev-parse", "HEAD")
        (wt / "later.py").write_text("x = 1\n", encoding="utf-8")
        git_in(wt, "add", "later.py")
        git_in(wt, "commit", "-m", "add later.py")
        scope_bases: list[str] = []

        def _spy_scope(_worktree: Path, branch: str) -> None:
            scope_bases.append(branch)

        monkeypatch.setattr(
            "cw.codex_review._verdict._synthesis.compute_branch_diff_scope",
            _spy_scope,
        )
        runner = _RoleAwareRunner(_clean)
        _review(wt, runner, base_ref=fork)
        assert runner.prompts
        assert all("later.py" in p for p in runner.prompts)
        assert all("mod.py" not in p for p in runner.prompts)
        assert scope_bases == ["main"]

    def test_a_mutating_role_parks_without_a_verdict(self, wt: Path) -> None:
        def _hook_writes(worktree: Path) -> None:
            (worktree / "hook.txt").write_text("x\n", encoding="utf-8")

        runner = _RoleAwareRunner(_clean, side_effect=_hook_writes)
        round_ = _review(wt, runner)
        assert len(runner.roles) == 1
        assert round_.verdict is None
        assert round_.backend_down is False
        blocker = round_.result.blocker
        assert blocker is not None
        assert blocker.reason == CODEX_REVIEW_WORKTREE_MUTATED
        assert blocker.retry_eligible is False
        assert blocker.details == (
            f"backend=claude; role={runner.roles[0]}; git status changed: ?? hook.txt"
        )
        # #4249: an attributable write is pinned under a ref and reset.
        assert not (wt / "hook.txt").exists()

    def test_a_restored_write_reaches_recovery_refs(self, wt: Path) -> None:
        def _hook_writes(worktree: Path) -> None:
            (worktree / "hook.txt").write_text("x\n", encoding="utf-8")

        refs: list[str] = []
        _review(
            wt, _RoleAwareRunner(_clean, side_effect=_hook_writes), recovery_refs=refs
        )
        assert len(refs) == 1
        assert refs[0].startswith("refs/cw/read-only-role-writes/")

    def test_a_snapshot_failure_is_not_a_backend_outage(self) -> None:
        failures = [
            ReviewerRunFailure(role="r", reason=CODEX_ERROR, detail=SNAPSHOT_FAILED)
        ]
        assert core._backend_down([], failures) is False
        plain = [ReviewerRunFailure(role="r", reason=CODEX_ERROR)]
        assert core._backend_down([], plain) is True


class TestToleratedPaths:
    """#3693: ``tolerated`` reaches the per-role mutation check."""

    @staticmethod
    def _rewrite_tolerated(worktree: Path) -> None:
        (worktree / "mod.py").write_text("def changed():\n    pass\n", encoding="utf-8")

    def test_a_role_rewriting_a_tolerated_path_is_a_normal_round(
        self, wt: Path
    ) -> None:
        runner = _RoleAwareRunner(_clean, side_effect=self._rewrite_tolerated)
        round_ = _review(wt, runner, tolerated=frozenset({"mod.py"}))
        assert round_.result.blocker is None
        assert round_.verdict is not None

    def test_the_same_rewrite_unlisted_parks_as_worktree_mutated(
        self, wt: Path
    ) -> None:
        runner = _RoleAwareRunner(_clean, side_effect=self._rewrite_tolerated)
        round_ = _review(wt, runner)
        assert round_.result.blocker is not None
        assert round_.result.blocker.reason == CODEX_REVIEW_WORKTREE_MUTATED

    def test_run_claude_review_forwards_tolerated_to_run_claude_roles(
        self, wt: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = core.run_claude_roles
        seen: list[object] = []

        def _spy(**kwargs: Any) -> object:
            seen.append(kwargs["owner"].tolerated)
            return real(**kwargs)

        monkeypatch.setattr(core, "run_claude_roles", _spy)
        _review(wt, _RoleAwareRunner(_clean), tolerated=frozenset({"mod.py"}))
        assert seen == [frozenset({"mod.py"})]


#: The ``CONFIRM_PROMPT_PAYLOAD`` items (the operator-facing egress disclosure),
#: each with the markers seeded for it below. The test rebuilds the constant from
#: these keys, so an item added to or reworded in the disclosure fails here until
#: this table and the prompt builder agree with it.
_PLAN_ITEM = "the approved plan (`.cw/plan.md`)"
_TICKET_ITEM = "the ticket title and body"
_COMMENTS_ITEM = (
    "the ticket's comments (every comment the pipeline did not post itself, "
    "fetched live from the tracker)"
)
_DISPOSITIONS_ITEM = "the finding dispositions an operator already settled"
_CONFIG_ITEM = (
    "the repo's review configuration (reviewer agent specs, "
    "`.claude/review-extras.md`, the `CLAUDE.md` quality gates and ruff settings)"
)
_PAYLOAD_ITEMS = (
    _PLAN_ITEM,
    _TICKET_ITEM,
    _COMMENTS_ITEM,
    _DISPOSITIONS_ITEM,
    _CONFIG_ITEM,
)
_PAYLOAD_MARKERS = {
    _PLAN_ITEM: ("PLAN-MARKER-7f3a",),
    _TICKET_ITEM: ("TICKET-TITLE-MARKER-7f3a", "TICKET-BODY-MARKER-7f3a"),
    _COMMENTS_ITEM: ("OPERATOR-COMMENT-MARKER-7f3a",),
    _DISPOSITIONS_ITEM: ("SETTLED-RATIONALE-MARKER-7f3a",),
    _CONFIG_ITEM: (
        "REVIEW-EXTRAS-MARKER-7f3a",
        "QUALITY-GATES-MARKER-7f3a",
        "RUFF-IGNORE-MARKER-ZZ9",
    ),
}
_PIPELINE_COMMENT_MARKER = "PIPELINE-COMMENT-MARKER-7f3a"


class TestConfirmPromptPayload:
    """#2791: ``CONFIRM_PROMPT_PAYLOAD`` matches what the Claude prompt carries."""

    def test_the_disclosed_items_are_exactly_what_the_role_prompts_carry(
        self, wt_with_config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wt = wt_with_config
        assert (
            ", ".join(_PAYLOAD_ITEMS[:-1]) + ", and " + _PAYLOAD_ITEMS[-1]
            == CONFIRM_PROMPT_PAYLOAD
        )
        assert set(_PAYLOAD_MARKERS) == set(_PAYLOAD_ITEMS)
        _write(wt / ".cw" / "plan.md", "# Plan\nPLAN-MARKER-7f3a\n")
        _write(
            wt / CONTEXT_JSON_RELATIVE_PATH,
            json.dumps(
                {
                    TICKET_TITLE_KEY: "TICKET-TITLE-MARKER-7f3a",
                    TICKET_BODY_KEY: "TICKET-BODY-MARKER-7f3a",
                }
            ),
        )
        _write(wt / "CLAUDE.md", "## Quality Gates\nQUALITY-GATES-MARKER-7f3a\n")
        _write(
            wt / "pyproject.toml",
            '[tool.ruff.lint]\nignore = ["RUFF-IGNORE-MARKER-ZZ9"]\n',
        )
        for filename in _REVIEWER_ROLE_AGENT_FILES.values():
            _write(wt / ".claude" / "agents" / filename, f"AGENT-SPEC-{filename}\n")
        served = _serve_comments(
            monkeypatch,
            [
                {
                    "author": {"login": "operator"},
                    "body": "OPERATOR-COMMENT-MARKER-7f3a",
                },
                {
                    "author": {"login": "operator"},
                    "body": f"{_PIPELINE_COMMENT_MARKER}\n{AGENT_COMMENT_MARKER}",
                },
            ],
        )
        task = _task().model_copy(
            update={
                "finding_dispositions": _disposition_ledger(
                    rationale="SETTLED-RATIONALE-MARKER-7f3a"
                )
            }
        )
        runner = _RoleAwareRunner(_clean)
        run_claude_review(
            runner=runner,
            task=task,
            worktree=wt,
            default_branch="main",
            base_branch="main",
            base_ref=None,
            model=None,
            wall_clock_budget_seconds=None,
            session_id="confirm-T-1",
            snapshots=served.ctx,
        )
        assert runner.prompts
        for role, prompt in zip(runner.roles, runner.prompts, strict=True):
            for markers in _PAYLOAD_MARKERS.values():
                for marker in markers:
                    assert marker in prompt, (role, marker)
            assert f"AGENT-SPEC-{_REVIEWER_ROLE_AGENT_FILES[role]}" in prompt
            assert _PIPELINE_COMMENT_MARKER not in prompt


class TestReviewConfigProvenance:
    """The Claude confirm round reads configuration from the default branch (#3038)."""

    def test_a_pinned_sha_diff_base_still_reads_origin_main_config(
        self, wt_with_config: Path
    ) -> None:
        pinned = git_in(wt_with_config, "merge-base", "origin/main", "HEAD")
        assert len(pinned) == 40

        round_ = _review(wt_with_config, _RoleAwareRunner(_clean), base_ref=pinned)

        assert round_.verdict is not None
        config = round_.verdict.review_config
        assert config is not None
        assert config.default_branch == "main"
        assert config.ref == "origin/main"
        assert config.present == [_EXTRAS_PATH]

    def test_a_branch_edit_to_the_extras_is_recorded_and_not_applied(
        self, wt_with_config: Path
    ) -> None:
        _write(wt_with_config / _EXTRAS_PATH, "BRANCH-EXTRAS-MARKER\n")
        git_in(wt_with_config, "commit", "-am", "branch edits its extras")
        runner = _RoleAwareRunner(_clean)

        round_ = _review(wt_with_config, runner)

        assert round_.verdict is not None
        assert round_.verdict.review_config is not None
        assert round_.verdict.review_config.modified == [_EXTRAS_PATH]
        for prompt in runner.prompts:
            outside_diff = prompt.split("## Diff\n", 1)[0]
            assert "REVIEW-EXTRAS-MARKER-7f3a" in outside_diff
            assert "BRANCH-EXTRAS-MARKER" not in outside_diff
