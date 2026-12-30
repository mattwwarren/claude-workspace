"""Tests for cw.codex_fix_loop.commit — one cycle's guarded fix-and-commit (#2633).

The cycle is measured against its own clean start: a dirty worktree refuses
the cycle before codex runs, and the commit carries only the measured paths.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from cw._git import git_output as _real_git_output
from cw.codex_fix_loop import _build_fix_prompt, _commit_fix_cycle, commit, gates
from cw.codex_fix_loop.commit import (
    _FIX_SCOPE_RULES,
    _build_repair_prompt,
    _repair_standing_sections,
)
from cw.codex_fix_loop.gates import GatePlan, PlannedGate
from cw.codex_review import (
    CODEX_FIX_DIRTY_START,
    CODEX_FIX_HOOK_FAILED,
    CODEX_FIX_SCOPE_DRIFT,
    CODEX_FIX_SCOPE_VIOLATION,
    CODEX_TIMEOUT,
    REVIEW_CONFIG_UNAVAILABLE_CATEGORY,
)
from cw.codex_runner import CodexRunResult
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.stage_preamble import CW_POSTS_RULE
from cw.stage_verification import fence
from cw.stage_verification.baseline import (
    CycleBaseline,
    DirtyStart,
    capture_cycle_baseline,
)
from cw.stage_verification.fence import (
    StagedSetMismatchError,
    scope_violation_breach,
)
from cw.stage_verification.growth import LoopGrowthBudget
from cw.stage_verification.impl_block import RefusalKind
from tests._codex_review_helpers import (
    _install_pre_commit_hook,
    _measured_from_head,
    _seed_conflicting_cherry_pick,
    _stage_merge_from_other_branch,
    _write,
    assert_clean_after_refusal,
    refused_provenance,
)
from tests._shared.autofix_repo import (
    AUTOFIXED_SOURCE,
    RUFF_PYPROJECT,
    UNSORTED_SOURCE,
    ruff_is_clean,
)
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.git_repos import git_in
from tests._shared.review_builders import _make_finding
from tests.test_codex_fix_loop import (
    _CLEAN_DOC,
    _CONTENT,
    _MANIFEST,
    _MF_DOC,
    _PYPROJECT_CONTENT,
    _editor,
    _FixLoopRunner,
    _run_loop,
    _with_plan,
    _worktree,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.stage_verification.fence import FenceBreach

_SENSITIVE = {
    ".claude/sensitive-files.yml": _MANIFEST,
    "pyproject.toml": _PYPROJECT_CONTENT,
}


def _blocker_reason(out: AutoDevResult) -> str:
    assert out.status == "blocked"
    assert out.blocker is not None
    return out.blocker.reason


def _heads(worktree: Path) -> tuple[str, str, str]:
    """HEAD, the branch's commit count, and the pushed origin tip."""
    return (
        git_in(worktree, "rev-parse", "HEAD"),
        git_in(worktree, "rev-list", "--count", "HEAD"),
        git_in(worktree, "rev-parse", "origin/feature"),
    )


class TestDirtyStartRefusal:
    def test_merge_head_parks_before_codex_runs(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """Evidence 3 repro: a staged merge is never read as a cycle edit."""
        worktree = _worktree(make_git_repo, "wt-dirty-merge", manifest=_SENSITIVE)
        _stage_merge_from_other_branch(
            worktree, {"pyproject.toml": '[project]\nname = "main"\n'}
        )
        head = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor("new.py")])

        out, _ = _run_loop(runner, worktree, session_id="s-dirty-merge")

        assert _blocker_reason(out) == CODEX_FIX_DIRTY_START
        assert runner.fix_calls == 0
        assert git_in(worktree, "rev-parse", "HEAD") == head
        assert git_in(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
        assert "pyproject.toml" in git_in(worktree, "diff", "--cached", "--name-only")

    def test_prestaged_squash_pyproject_parks_without_commit_or_push(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-dirty-squash", manifest=_SENSITIVE)
        _stage_merge_from_other_branch(
            worktree, {"pyproject.toml": '[project]\nname = "main"\n'}, squash=True
        )
        before = _heads(worktree)
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor("new.py")])

        out, _ = _run_loop(runner, worktree, session_id="s-dirty-squash")

        assert _blocker_reason(out) == CODEX_FIX_DIRTY_START
        assert runner.fix_calls == 0
        assert _heads(worktree) == before
        assert "M  pyproject.toml" in git_in(worktree, "status", "--porcelain")

    def test_unmerged_index_without_merge_head_parks_as_dirty_start(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-dirty-pick")
        _seed_conflicting_cherry_pick(worktree)
        head = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-dirty-pick")

        assert _blocker_reason(out) == CODEX_FIX_DIRTY_START
        assert runner.fix_calls == 0
        assert git_in(worktree, "rev-parse", "HEAD") == head
        assert len(git_in(worktree, "ls-files", "-u").splitlines()) == 3
        assert "<<<<<<<" in (worktree / "pyproject.toml").read_text()

    def test_unstaged_edit_and_untracked_file_park_as_dirty_start(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-dirty-hand")
        _write(worktree / "new.py", "edited by hand\n")
        _write(worktree / "stray.py", "x = 1\n")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-dirty-hand")

        assert _blocker_reason(out) == CODEX_FIX_DIRTY_START
        assert out.blocker is not None
        assert "stray.py" in out.blocker.details
        assert runner.fix_calls == 0


class TestBeginCycle:
    def test_baseline_probe_git_failure_parks_codex_error(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-begin-fail")

        def _boom(
            _worktree: Path, *, tolerated: frozenset[str]
        ) -> CycleBaseline | DirtyStart:
            assert tolerated == frozenset()
            raise subprocess.CalledProcessError(128, ["git", "rev-parse"])

        monkeypatch.setattr(commit, "capture_cycle_baseline", _boom)
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-begin-fail")

        assert _blocker_reason(out) == "codex_error"
        assert runner.fix_calls == 0


class TestCleanStartInvariant:
    def test_fix_commit_contains_only_the_cycles_changes(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-invariant")
        seen: list[CycleBaseline | DirtyStart] = []
        real = capture_cycle_baseline

        def _spy(
            path: Path, *, tolerated: frozenset[str]
        ) -> CycleBaseline | DirtyStart:
            assert tolerated == frozenset()
            seen.append(real(path, tolerated=tolerated))
            return seen[-1]

        monkeypatch.setattr(commit, "capture_cycle_baseline", _spy)
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-invariant")

        assert out.status != "blocked"
        sha = git_in(worktree, "rev-parse", "HEAD")
        changed = git_in(
            worktree, "diff-tree", "--no-commit-id", "--name-only", "-r", sha
        )
        assert changed.split() == ["fix.py"]
        assert isinstance(seen[0], CycleBaseline)
        assert seen[0].tree_sha == git_in(worktree, "rev-parse", f"{sha}~1^{{tree}}")


_REVIEW_ARTIFACTS = (
    ".claude/review-verdict.md",
    ".claude/review-verdict.json",
    ".claude/review-verdict-unparseable.md",
)


def _writes_nothing(_worktree: Path, _argv: list[str]) -> CodexRunResult:
    return CodexRunResult(returncode=0, stdout="", stderr="")


class TestTrackedReviewArtifacts:
    """#2689: a tracked review artifact the review rewrote is cw-owned."""

    @staticmethod
    def _tracked(make_git_repo: Callable[..., Path], name: str, artifact: str) -> Path:
        """A worktree whose pushed feature history tracks *artifact*."""
        return _worktree(
            make_git_repo, name, feature_files={"new.py": _CONTENT, artifact: "old\n"}
        )

    @pytest.mark.parametrize("artifact", _REVIEW_ARTIFACTS)
    def test_rewritten_artifact_is_not_dirty_and_not_committed(
        self, make_git_repo: Callable[..., Path], artifact: str
    ) -> None:
        worktree = self._tracked(make_git_repo, "wt-tracked-art", artifact)
        _write(worktree / artifact, "rewritten by review\n")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-tracked-art")

        assert out.status != "blocked"
        assert runner.fix_calls == 1
        head, _count, origin_tip = _heads(worktree)
        changed = git_in(
            worktree, "diff-tree", "--no-commit-id", "--name-only", "-r", head
        )
        assert changed.split() == ["fix.py"]
        assert origin_tip == head
        assert artifact in git_in(worktree, "diff", "--name-only").split()

    def test_tracked_artifact_plus_other_edit_still_parks_naming_the_other(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        artifact = _REVIEW_ARTIFACTS[0]
        worktree = self._tracked(make_git_repo, "wt-tracked-other", artifact)
        _write(worktree / artifact, "rewritten by review\n")
        _write(worktree / "new.py", "edited by hand\n")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-tracked-other")

        assert _blocker_reason(out) == CODEX_FIX_DIRTY_START
        assert out.blocker is not None
        assert "new.py" in out.blocker.details
        assert artifact not in out.blocker.details
        assert runner.fix_calls == 0

    @pytest.mark.parametrize("artifact", _REVIEW_ARTIFACTS)
    def test_artifact_staged_at_start_is_left_out_of_the_cycle_commit(
        self, make_git_repo: Callable[..., Path], artifact: str
    ) -> None:
        worktree = self._tracked(make_git_repo, "wt-tracked-staged", artifact)
        _write(worktree / artifact, "rewritten by review\n")
        git_in(worktree, "add", artifact)
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-tracked-staged")

        assert out.status != "blocked"
        head = git_in(worktree, "rev-parse", "HEAD")
        changed = git_in(
            worktree, "diff-tree", "--no-commit-id", "--name-only", "-r", head
        )
        assert changed.split() == ["fix.py"]
        assert artifact not in git_in(worktree, "diff", "--cached", "--name-only")

    def test_no_op_fix_with_modified_artifact_is_a_tolerated_no_op(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        artifact = _REVIEW_ARTIFACTS[1]
        worktree = self._tracked(make_git_repo, "wt-tracked-noop", artifact)
        _write(worktree / artifact, "rewritten by review\n")
        before = _heads(worktree)

        sha = _commit_fix_cycle(
            worktree,
            cycle=1,
            findings=[_make_finding()],
            measured_paths=frozenset(),
            review_artifacts=frozenset({artifact}),
        )

        assert sha is None
        assert _heads(worktree) == before
        assert artifact not in git_in(worktree, "diff", "--cached", "--name-only")
        assert artifact in git_in(worktree, "diff", "--name-only").split()

    def test_loop_with_no_op_fix_and_modified_artifact_counts_the_cycle(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        artifact = _REVIEW_ARTIFACTS[2]
        worktree = self._tracked(make_git_repo, "wt-tracked-noop-loop", artifact)
        _write(worktree / artifact, "rewritten by review\n")
        before = _heads(worktree)
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_writes_nothing])

        out, _ = _run_loop(runner, worktree, session_id="s-tracked-noop-loop")

        assert out.status != "blocked"
        assert runner.fix_calls == 1
        assert _heads(worktree) == before

    def test_artifact_stays_modified_across_two_cycles(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        artifact = _REVIEW_ARTIFACTS[0]
        worktree = self._tracked(make_git_repo, "wt-tracked-two", artifact)
        _write(worktree / artifact, "rewritten by review\n")
        runner = _FixLoopRunner(
            [_MF_DOC, _MF_DOC, _CLEAN_DOC],
            fix_behaviors=[_editor("fix.py"), _editor("fix2.py")],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-tracked-two")

        assert out.status != "blocked"
        assert runner.fix_calls == 2
        assert artifact in git_in(worktree, "diff", "--name-only").split()


_TOLERATED_FILE = "tol.py"
_TOLERATED = frozenset({_TOLERATED_FILE})


class TestToleratedPaths:
    """#3693: an operator-tolerated dirty path never reaches a cycle commit."""

    @staticmethod
    def _tolerated_worktree(make_git_repo: Callable[..., Path], name: str) -> Path:
        """A pushed feature worktree whose tracked ``tol.py`` is dirty (`` M``)."""
        worktree = _worktree(
            make_git_repo,
            name,
            feature_files={"new.py": _CONTENT, _TOLERATED_FILE: "a = 1\n"},
        )
        _write(worktree / _TOLERATED_FILE, "a = 2\n")
        return worktree

    def test_the_cycle_commits_only_the_fix_and_leaves_the_tolerated_file_unstaged(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-commit")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(
            runner, worktree, session_id="s-tol-commit", tolerated=_TOLERATED
        )

        assert out.status != "blocked"
        assert runner.fix_calls == 1
        committed = git_in(worktree, "show", "--name-only", "--format=", "HEAD")
        assert committed.split() == ["fix.py"]
        assert git_in(worktree, "diff", "--cached", "--name-only") == ""
        assert git_in(worktree, "diff", "--name-only").split() == [_TOLERATED_FILE]
        assert (worktree / _TOLERATED_FILE).read_text() == "a = 2\n"

    def test_a_no_op_cycle_commits_nothing_and_does_not_trip_the_staged_guard(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-noop")
        before = _heads(worktree)
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_writes_nothing])

        out, _ = _run_loop(
            runner, worktree, session_id="s-tol-noop", tolerated=_TOLERATED
        )

        assert out.status != "blocked"
        assert runner.fix_calls == 1
        assert _heads(worktree) == before
        assert git_in(worktree, "diff", "--cached", "--name-only") == ""
        assert git_in(worktree, "diff", "--name-only").split() == [_TOLERATED_FILE]

    def test_the_same_dirty_path_unlisted_still_parks_dirty_start(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-unlisted")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-tol-unlisted")

        assert _blocker_reason(out) == CODEX_FIX_DIRTY_START
        assert runner.fix_calls == 0

    def test_a_tolerated_path_plus_an_unlisted_one_still_parks_dirty_start(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-mixed")
        _write(worktree / "stray.py", "x = 1\n")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(
            runner, worktree, session_id="s-tol-mixed", tolerated=_TOLERATED
        )

        assert _blocker_reason(out) == CODEX_FIX_DIRTY_START
        assert out.blocker is not None
        assert "stray.py" in out.blocker.details
        assert _TOLERATED_FILE not in out.blocker.details
        assert runner.fix_calls == 0

    def test_begin_cycle_hands_the_context_set_to_the_baseline_probe(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-begin")
        seen: list[frozenset[str]] = []
        real = capture_cycle_baseline

        def _spy(
            path: Path, *, tolerated: frozenset[str]
        ) -> CycleBaseline | DirtyStart:
            seen.append(tolerated)
            return real(path, tolerated=tolerated)

        monkeypatch.setattr(commit, "capture_cycle_baseline", _spy)
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])

        _run_loop(runner, worktree, session_id="s-tol-begin", tolerated=_TOLERATED)

        assert seen[0] == _TOLERATED

    def test_left_edits_is_false_for_a_tolerated_only_tree(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-left")

        assert commit._left_edits(worktree, _TOLERATED) is False
        assert commit._left_edits(worktree, frozenset()) is True

    def test_left_edits_is_true_for_an_unlisted_path_beside_a_tolerated_one(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-left-mixed")
        _write(worktree / "stray.py", "x = 1\n")

        assert commit._left_edits(worktree, _TOLERATED) is True

    def test_a_failed_invocation_does_not_claim_left_edits_for_a_tolerated_path(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The park path reads ``ctx.tolerated``: only the tolerated file is dirty."""
        worktree = self._tolerated_worktree(make_git_repo, "wt-tol-timeout")
        monkeypatch.setattr(
            "cw.codex_fix_loop.cycle_restore.git_output",
            _git_output_failing_on("reset"),
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[TestInvocationFailure._timeout_after(False)],
        )

        out, _ = _run_loop(
            runner, worktree, session_id="s-tol-timeout", tolerated=_TOLERATED
        )

        assert _blocker_reason(out) == CODEX_TIMEOUT
        assert out.blocker is not None
        assert "left uncommitted edits" not in out.blocker.details


def _then_staging_race_py[**P, R](
    real: Callable[P, R], worktree: Path
) -> Callable[P, R]:
    """*real*, which stages an unmeasured ``race.py`` right after it returns."""

    def _racing(*args: P.args, **kwargs: P.kwargs) -> R:
        result = real(*args, **kwargs)
        _write(worktree / "race.py", "r = 1\n")
        git_in(worktree, "add", "race.py")
        return result

    return _racing


class TestStagedSetGuard:
    def test_extra_staged_path_parks_uncommitted(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-staged-extra")
        head = git_in(worktree, "rev-parse", "HEAD")
        racing = _then_staging_race_py(commit._cycle_breach, worktree)
        monkeypatch.setattr(commit, "_cycle_breach", racing)
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-staged-extra")

        assert _blocker_reason(out) == CODEX_FIX_SCOPE_DRIFT
        assert out.blocker is not None
        assert "Staged but not measured:\n- race.py" in out.blocker.details
        assert git_in(worktree, "rev-parse", "HEAD") == head
        assert git_in(worktree, "rev-parse", "origin/feature") == head
        assert "race.py" in git_in(worktree, "diff", "--cached", "--name-only")

    def test_fix_invocation_that_commits_itself_parks_uncommitted(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-staged-selfcommit")
        start_head = git_in(worktree, "rev-parse", "HEAD")

        def _self_commit(path: Path, _argv: list[str]) -> CodexRunResult:
            _write(path / "fix.py", "patched = 1\n")
            git_in(path, "add", "fix.py")
            git_in(path, "commit", "-m", "codex committed on its own")
            return CodexRunResult(returncode=0, stdout="", stderr="")

        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_self_commit])

        out, _ = _run_loop(runner, worktree, session_id="s-staged-selfcommit")

        assert _blocker_reason(out) == CODEX_FIX_SCOPE_DRIFT
        assert out.blocker is not None
        assert out.blocker.recovery_hint is not None
        assert f"git log {start_head}..HEAD" in out.blocker.recovery_hint
        assert git_in(worktree, "rev-parse", "origin/feature") == start_head

    def test_editor_that_writes_nothing_is_a_tolerated_no_op(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-staged-noop")

        assert (
            _commit_fix_cycle(
                worktree,
                cycle=1,
                findings=[_make_finding()],
                measured_paths=frozenset(),
            )
            is None
        )


class TestScopeViolationUsesBaseline:
    def test_cycle_edit_of_sensitive_path_still_parks(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-sv-baseline", manifest=_SENSITIVE)
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[_editor("pyproject.toml", '[project]\nname = "z"\n')],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-sv-baseline")

        assert _blocker_reason(out) == CODEX_FIX_SCOPE_VIOLATION
        assert out.blocker is not None
        assert out.blocker.recovery_hint is not None
        assert "git stash apply refs/cw/refused-cycles/" in out.blocker.recovery_hint
        assert git_in(worktree, "status", "--porcelain") == ""

    def test_a_breach_park_records_fix_stage_provenance(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-sv-provenance", manifest=_SENSITIVE)
        start = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[_editor("pyproject.toml", '[project]\nname = "z"\n')],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-sv-provenance")

        assert _blocker_reason(out) == CODEX_FIX_SCOPE_VIOLATION
        record = refused_provenance(worktree)
        assert record.stage == "fix"
        assert record.refusal.kind is RefusalKind.OTHER
        assert record.refusal.reason == CODEX_FIX_SCOPE_VIOLATION
        assert "pyproject.toml" in record.refusal.diagnostics
        assert record.manifest == ("pyproject.toml",)
        assert record.source_head == start
        assert record.repair.attempted is False
        assert record.first_refusal is None


class TestCycleBreachOrder:
    def test_scope_violation_is_checked_before_fence(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(
            _worktree(make_git_repo, "wt-breach-order", manifest=_SENSITIVE)
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[_editor("pyproject.toml", '[project]\nname = "z"\n')],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-breach-order")

        assert _blocker_reason(out) == CODEX_FIX_SCOPE_VIOLATION


class TestGrowthBreachLoopBudget:
    """#2648: the loop-wide budget rides the growth guard's switch."""

    _BUDGET = LoopGrowthBudget(
        start_sha="a" * 40, per_finding_lines=40, allowed_lines=40
    )

    @staticmethod
    def _spy(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
        calls: list[dict[str, object]] = []

        def _check(*_args: object, **kwargs: object) -> None:
            calls.append(kwargs)

        monkeypatch.setattr(commit, "check_growth_budget", _check)
        return calls

    def _breach(self, tmp_path: Path, *, enabled: bool) -> FenceBreach | None:
        ctx = SimpleNamespace(worktree=tmp_path, cycle=2)
        return commit._growth_breach(
            cast("commit._CycleContext", ctx),
            CycleBaseline(head_sha="h", tree_sha="t"),
            findings=[_make_finding()],
            allowed_files=frozenset({"new.py"}),
            guards=commit._GrowthGuards(enabled, 40, None, loop_budget=self._BUDGET),
        )

    def test_loop_budget_is_forwarded_unchanged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._spy(monkeypatch)

        assert self._breach(tmp_path, enabled=True) is None
        assert [c["loop_budget"] for c in calls] == [self._BUDGET]

    def test_switch_off_skips_the_check(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._spy(monkeypatch)

        assert self._breach(tmp_path, enabled=False) is None
        assert calls == []


_GIT_BIN = "git"


def _git_output_failing_on(subcommand: str) -> Callable[..., str]:
    """A ``git_output`` stand-in that exits 128 on *subcommand*, else delegates."""

    def _fake(argv: list[str], *, cwd: Path) -> str:
        if argv[0] == subcommand:
            raise subprocess.CalledProcessError(128, [_GIT_BIN, *argv])
        return _real_git_output(argv, cwd=cwd)

    return _fake


class TestInvocationFailure:
    """Advisory soundness RISK 1: a failed invocation that left edits behind."""

    @staticmethod
    def _timeout_after(
        write: bool,
    ) -> Callable[[Path, list[str]], CodexRunResult]:
        def _behave(path: Path, _argv: list[str]) -> CodexRunResult:
            if write:
                _write(path / "half.py", "half = 1\n")
            return CodexRunResult(returncode=1, stdout="", stderr="", timed_out=True)

        return _behave

    def test_timeout_with_partial_edits_restores_and_stays_retry_eligible(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#2967: a verified restore removes the only reason to suppress retry."""
        worktree = _worktree(make_git_repo, "wt-timeout-dirty")
        start = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[self._timeout_after(True)])

        out, _ = _run_loop(runner, worktree, session_id="s-timeout-dirty")

        assert _blocker_reason(out) == CODEX_TIMEOUT
        assert out.blocker is not None
        assert out.blocker.retry_eligible is True
        assert "left uncommitted edits" not in out.blocker.details
        assert "refs/cw/refused-cycles/" in out.blocker.details
        assert_clean_after_refusal(worktree, start)

    @staticmethod
    def _limited_after(write: bool) -> Callable[[Path, list[str]], CodexRunResult]:
        def _behave(path: Path, _argv: list[str]) -> CodexRunResult:
            if write:
                _write(path / "half.py", "half = 1\n")
            return usage_limit_result()

        return _behave

    def test_a_usage_limit_with_a_restored_tree_parks_as_such(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#4171: the reason, the ref and the provenance record say usage limit."""
        worktree = _worktree(make_git_repo, "wt-usage-limit")
        start = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[self._limited_after(True)])

        out, _ = _run_loop(runner, worktree, session_id="s-usage-limit")

        assert _blocker_reason(out) == "codex_usage_limit"
        assert out.blocker is not None
        assert out.blocker.retry_eligible is True
        assert out.blocker.details.startswith(
            "codex fix cycle 1 failed (codex_usage_limit): "
            f"{USAGE_LIMIT_MESSAGE.rstrip('.')}. "
        )
        assert_clean_after_refusal(worktree, start)
        assert refused_provenance(worktree).refusal.reason == "codex_usage_limit"

    def test_a_usage_limit_that_left_edits_stays_codex_error(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#4171 (A8): an unrestored tree keeps the ``codex_error`` park."""
        worktree = _worktree(make_git_repo, "wt-usage-limit-dirty")
        monkeypatch.setattr(
            "cw.codex_fix_loop.cycle_restore.git_output",
            _git_output_failing_on("reset"),
        )
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[self._limited_after(True)])

        out, _ = _run_loop(runner, worktree, session_id="s-usage-limit-dirty")

        assert _blocker_reason(out) == "codex_error"
        assert out.blocker is not None
        assert out.blocker.retry_eligible is None
        assert USAGE_LIMIT_MESSAGE.rstrip(".") in out.blocker.details
        assert "left uncommitted edits" in out.blocker.details

    def test_a_failed_invocation_records_fix_stage_provenance(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-timeout-provenance")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[self._timeout_after(True)])

        out, _ = _run_loop(runner, worktree, session_id="s-timeout-provenance")

        assert _blocker_reason(out) == CODEX_TIMEOUT
        record = refused_provenance(worktree)
        assert record.stage == "fix"
        assert record.refusal.kind is RefusalKind.OTHER
        assert record.refusal.reason == CODEX_TIMEOUT
        assert record.manifest == ("half.py",)

    def test_a_failed_invocation_records_its_stderr_as_diagnostics(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-stderr-provenance")

        def _explode(path: Path, _argv: list[str]) -> CodexRunResult:
            _write(path / "half.py", "half = 1\n")
            return CodexRunResult(returncode=1, stdout="", stderr="codex exploded here")

        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_explode])

        _run_loop(runner, worktree, session_id="s-stderr-provenance")

        record = refused_provenance(worktree)
        assert "codex exploded here" in record.refusal.diagnostics

    def test_timeout_with_partial_edits_and_failed_restore_is_not_retry_eligible(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-timeout-norestore")
        monkeypatch.setattr(
            "cw.codex_fix_loop.cycle_restore.git_output",
            _git_output_failing_on("reset"),
        )
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[self._timeout_after(True)])

        out, _ = _run_loop(runner, worktree, session_id="s-timeout-norestore")

        assert _blocker_reason(out) == CODEX_TIMEOUT
        assert out.blocker is not None
        assert out.blocker.retry_eligible is None
        assert "left uncommitted edits" in out.blocker.details
        assert CODEX_FIX_DIRTY_START in out.blocker.details
        assert "could not reset the worktree" in out.blocker.details

    def test_timeout_with_clean_tree_stays_retry_eligible(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-timeout-clean")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[self._timeout_after(False)])

        out, _ = _run_loop(runner, worktree, session_id="s-timeout-clean")

        assert _blocker_reason(out) == CODEX_TIMEOUT
        assert out.blocker is not None
        assert out.blocker.retry_eligible is True
        assert "left uncommitted edits" not in out.blocker.details

    def test_unmeasurable_tree_keeps_the_transient_park(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-timeout-probe-fail")
        real = capture_cycle_baseline
        calls: list[Path] = []

        def _second_call_fails(
            path: Path, *, tolerated: frozenset[str]
        ) -> CycleBaseline | DirtyStart:
            assert tolerated == frozenset()
            calls.append(path)
            if len(calls) > 1:
                raise subprocess.CalledProcessError(128, ["git", "status"])
            return real(path, tolerated=tolerated)

        monkeypatch.setattr(commit, "capture_cycle_baseline", _second_call_fails)
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[self._timeout_after(True)])

        out, _ = _run_loop(runner, worktree, session_id="s-timeout-probe-fail")

        assert _blocker_reason(out) == CODEX_TIMEOUT
        assert out.blocker is not None
        assert out.blocker.retry_eligible is True


class TestCommitFixCycleGuard:
    def test_extra_staged_path_raises_and_leaves_head(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-guard-direct")
        head = git_in(worktree, "rev-parse", "HEAD")
        _write(worktree / "fix.py", "patched = 1\n")
        git_in(worktree, "add", "fix.py")

        with pytest.raises(StagedSetMismatchError) as excinfo:
            _commit_fix_cycle(
                worktree,
                cycle=1,
                findings=[_make_finding()],
                measured_paths=frozenset(),
            )

        assert excinfo.value.staged == frozenset({"fix.py"})
        assert git_in(worktree, "rev-parse", "HEAD") == head

    def test_clean_tree_with_measured_paths_raises(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-guard-clean")

        with pytest.raises(StagedSetMismatchError) as excinfo:
            _commit_fix_cycle(
                worktree,
                cycle=1,
                findings=[_make_finding()],
                measured_paths=frozenset({"fix.py"}),
            )

        assert excinfo.value.staged == frozenset()

    def test_measured_paths_matching_the_staged_set_commit(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-guard-match")
        _write(worktree / "fix.py", "patched = 1\n")

        sha = _commit_fix_cycle(
            worktree,
            cycle=1,
            findings=[_make_finding()],
            measured_paths=_measured_from_head(worktree),
        )

        assert sha == git_in(worktree, "rev-parse", "HEAD")


_ONCE_FAILING_HOOK = (
    "#!/bin/sh\n"
    'counter="$(git rev-parse --git-dir)/pre-commit-calls"\n'
    'if [ -f "$counter" ]; then exit 0; fi\n'
    'echo 1 > "$counter"\n'
    "exit 1\n"
)


class TestHookFailure:
    def _run(
        self, make_git_repo: Callable[..., Path], name: str, hook: str
    ) -> tuple[AutoDevResult, Path, str, _FixLoopRunner]:
        worktree = _worktree(make_git_repo, name)
        _install_pre_commit_hook(worktree, hook)
        head = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])
        out, _ = _run_loop(runner, worktree, session_id=f"s-{name}")
        return out, worktree, head, runner

    def test_persistent_hook_failure_parks_as_hook_failed(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        out, worktree, head, runner = self._run(
            make_git_repo, "wt-hook-lint", "#!/bin/sh\necho LINT-ERROR-XYZ\nexit 1\n"
        )

        assert _blocker_reason(out) == CODEX_FIX_HOOK_FAILED
        assert out.blocker is not None
        assert "LINT-ERROR-XYZ" in out.blocker.details
        assert "Repair turn: not attempted." in out.blocker.details
        assert out.blocker.recovery_hint is not None
        assert "git stash apply refs/cw/refused-cycles/" in out.blocker.recovery_hint
        assert runner.fix_calls == 1
        assert_clean_after_refusal(worktree, head)

    def test_secret_scanner_hook_failure_does_not_post_output(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        out, *_ = self._run(
            make_git_repo,
            "wt-hook-scanner",
            "#!/bin/sh\necho '- hook id: gitleaks'\necho '- exit code: 1'\n"
            "echo 'leaked SECRET-ABC123'\nexit 1\n",
        )

        assert out.blocker is not None
        assert out.blocker.recovery_hint is not None
        assert "SECRET-ABC123" not in out.blocker.details
        assert "SECRET-ABC123" not in out.blocker.recovery_hint
        assert "gitleaks" in out.blocker.details
        assert "exit code 1" in out.blocker.details

    def test_hook_rewrite_retry_still_succeeds(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        out, worktree, head, runner = self._run(
            make_git_repo, "wt-hook-once", _ONCE_FAILING_HOOK
        )

        assert out.status != "blocked"
        assert git_in(worktree, "rev-parse", "HEAD~1") == head
        # The re-stage retry resolves it: no repair turn (#2987).
        assert runner.fix_calls == 1

    def test_non_hook_commit_failure_stays_codex_error(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-hook-noident")
        # An empty committer name makes `git commit` itself fail, no hook.
        git_in(worktree, "config", "user.name", "")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-hook-noident")

        assert _blocker_reason(out) == "codex_error"
        bundle = diagnostics_bundle_dir("s-hook-noident")
        [failure] = bundle.glob("fix-cycle-1-runtime_error-*.json")
        # The commit's stderr is captured now, not lost to the driver log.
        assert "empty ident name" in failure.read_text(encoding="utf-8")

    def test_push_failure_stays_codex_error(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-hook-push")
        _install_pre_commit_hook(worktree, "#!/bin/sh\nexit 0\n")
        git_in(worktree, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(runner, worktree, session_id="s-hook-push")

        assert _blocker_reason(out) == "codex_error"


class TestFixPromptConstraints:
    _FINDINGS = (_make_finding(file="new.py", summary="MFA"),)

    def _prompt(self, **extra: str | None) -> str:
        return _build_fix_prompt(
            list(self._FINDINGS),
            plan_text="plan body",
            ticket_text="ticket body",
            cycle=1,
            allowed_files=frozenset({"new.py"}),
            **extra,
        )

    def test_default_prompt_is_byte_identical(self) -> None:
        default = self._prompt()

        assert default == self._prompt(constraints_section=None)
        assert "Binding Operator Constraints" not in default

    def test_constraints_section_rendered_after_scope_rules_before_fence(
        self,
    ) -> None:
        section = "## Binding Operator Constraints\nDo not add `foo_bar`."

        prompt = self._prompt(constraints_section=section)

        assert prompt.replace(f"{section}\n\n", "") == self._prompt()
        scope = prompt.index("## Scope Rules")
        constraints = prompt.index("## Binding Operator Constraints")
        fence = prompt.index("## Files You May Change")
        assert scope < constraints < fence


_GIT_STASH_BULLET = (
    "- Never run `git stash`, `git stash pop` or `git stash clear`: the stash "
    "stack is shared by every worktree of the repository. Set work aside with "
    "a temporary WIP commit instead."
)


class TestFixPromptGitStashRule:
    """#1418: the shared-stash rule rides the fix prompt and the repair prompt."""

    def test_the_rule_is_the_last_scope_bullet(self) -> None:
        assert _FIX_SCOPE_RULES.endswith(_GIT_STASH_BULLET)
        assert "toggles unless a finding explicitly requires one.\n- Never run" in (
            _FIX_SCOPE_RULES
        )

    def test_fix_prompt_carries_it(self) -> None:
        prompt = _build_fix_prompt(
            [_make_finding(file="new.py", summary="MFA")],
            plan_text=None,
            ticket_text=None,
            cycle=1,
        )

        assert _GIT_STASH_BULLET in prompt

    def test_repair_prompt_carries_it_through_the_real_standing_sections(
        self,
    ) -> None:
        prompt = _build_repair_prompt(
            "hook said no",
            cycle=1,
            standing_sections=_repair_standing_sections(None, None),
        )

        assert _GIT_STASH_BULLET in prompt


_PROCESS_WAIT_BULLET = (
    "- Never wait in a `while` or `until` loop on `pgrep` or `pidof`: they "
    "match every process on the host, including other worktrees' identical "
    "test runs, so the loop may never exit. Run the command in the "
    "foreground instead. A one-off call outside a loop is fine.\n"
)


class TestFixPromptProcessWaitRule:
    """#3029: the process-wait rule rides the fix prompt and the repair prompt."""

    def test_the_rule_sits_before_the_configuration_flags_bullet(self) -> None:
        flags = "- Do not add new configuration flags"
        assert f"{_PROCESS_WAIT_BULLET}{flags}" in _FIX_SCOPE_RULES
        assert _FIX_SCOPE_RULES.endswith(_GIT_STASH_BULLET)

    def test_fix_prompt_carries_it(self) -> None:
        prompt = _build_fix_prompt(
            [_make_finding(file="new.py", summary="MFA")],
            plan_text=None,
            ticket_text=None,
            cycle=1,
        )

        assert _PROCESS_WAIT_BULLET in prompt

    def test_repair_prompt_carries_it_through_the_real_standing_sections(
        self,
    ) -> None:
        prompt = _build_repair_prompt(
            "hook said no",
            cycle=1,
            standing_sections=_repair_standing_sections(None, None),
        )

        assert _PROCESS_WAIT_BULLET in prompt


class TestScopeViolationsConfigSource:
    """``scope_violations`` reads the registry from the default branch (#3038)."""

    def test_a_resolved_ref_with_no_manifest_is_empty(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-scope-no-manifest")

        hits = fence.scope_violations(
            worktree, ["pyproject.toml"], frozenset(), "small", "main"
        )

        assert hits == []

    def test_the_default_branch_manifest_decides_not_the_worktree(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-scope-manifest", manifest=_SENSITIVE)
        _write(worktree / ".claude" / "sensitive-files.yml", "sensitive_files: []\n")

        hits = fence.scope_violations(
            worktree, ["pyproject.toml"], frozenset(), "small", "main"
        )

        assert [h.path for h in hits] == ["pyproject.toml"]

    def test_an_unresolved_ref_fails_closed_for_every_out_of_scope_path(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-scope-unresolved", manifest=_SENSITIVE)

        hits = fence.scope_violations(
            worktree,
            ["a.py", "pyproject.toml", "kept.py"],
            frozenset({"kept.py"}),
            "small",
            "no-such-branch",
        )

        assert [h.path for h in hits] == ["a.py", "pyproject.toml"]
        for hit in hits:
            assert hit.category == REVIEW_CONFIG_UNAVAILABLE_CATEGORY
            assert hit.reason == (
                "review configuration unavailable (neither origin/no-such-branch "
                "nor no-such-branch resolves): the sensitive-files registry "
                "cannot be read, so this out-of-scope fix-cycle change is parked "
                "rather than allowed unchecked"
            )

    def test_nothing_out_of_scope_is_empty_even_when_unresolved(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-scope-unresolved-clean")

        hits = fence.scope_violations(
            worktree, ["kept.py"], frozenset({"kept.py"}), "small", "no-such-branch"
        )

        assert hits == []

    def test_the_unavailable_park_names_the_unavailable_configuration(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-scope-unresolved-park")
        hits = fence.scope_violations(
            worktree, ["a.py"], frozenset(), "small", "no-such-branch"
        )

        breach = scope_violation_breach(hits, 1)

        assert breach.reason == CODEX_FIX_SCOPE_VIOLATION
        assert "while the review configuration is unavailable" in breach.details


_HOST_KILL_BULLET = (
    "- Never stop a process by name or pattern (`killall`, `pkill` other than "
    "`pkill -P <pid>` on a process you started, or `kill` fed by `pgrep` or "
    "`pidof`): these match processes across the whole host, so they can kill "
    "another worktree's test run. Signal the pid of what you started instead.\n"
)


class TestFixPromptHostKillRule:
    """#4062: the host-kill rule rides the fix prompt and the repair prompt."""

    def test_the_rule_sits_before_the_process_wait_bullet(self) -> None:
        assert f"{_HOST_KILL_BULLET}{_PROCESS_WAIT_BULLET}" in _FIX_SCOPE_RULES

    def test_fix_prompt_carries_it(self) -> None:
        prompt = _build_fix_prompt(
            [_make_finding(file="new.py", summary="MFA")],
            plan_text=None,
            ticket_text=None,
            cycle=1,
        )

        assert _HOST_KILL_BULLET in prompt

    def test_repair_prompt_carries_it(self) -> None:
        prompt = _build_repair_prompt(
            "hook said no",
            cycle=1,
            standing_sections=_repair_standing_sections(None, None),
        )

        assert _HOST_KILL_BULLET in prompt


class TestFixPromptPostingRule:
    """#4594: a fix turn has the user's tracker tools, so it is told cw posts."""

    def test_fix_prompt_carries_it_once(self) -> None:
        prompt = _build_fix_prompt(
            [_make_finding(file="new.py", summary="MFA")],
            plan_text=None,
            ticket_text=None,
            cycle=1,
        )

        assert prompt.count(CW_POSTS_RULE) == 1

    def test_repair_prompt_carries_it_once_and_still_ends_with_the_output(
        self,
    ) -> None:
        prompt = _build_repair_prompt(
            "hook said no",
            cycle=1,
            standing_sections=_repair_standing_sections(None, None),
        )

        assert prompt.count(CW_POSTS_RULE) == 1
        assert prompt.endswith("hook said no")


def _ruff_gate_plan(*, autofix: bool) -> GatePlan:
    """One gate whose check always passes; its declared autofix is real ruff."""
    py = shlex.quote(sys.executable)
    command = (
        f"{py} -m ruff check --fix . && {py} -m ruff format ." if autofix else None
    )
    return GatePlan(
        script=None,
        gates=(PlannedGate("ruff", "true", 30.0, command),),
        why_unavailable=None,
    )


class TestFixCommitsAreAutofixed:
    """Acceptance (a), codex lane: a fix commit is lint and format clean (#3729)."""

    def _run(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        *,
        autofix: bool,
    ) -> tuple[Path, list[dict[str, object]]]:
        worktree = _worktree(
            make_git_repo,
            name,
            feature_files={"new.py": _CONTENT, "pyproject.toml": RUFF_PYPROJECT},
        )
        monkeypatch.setattr(
            commit,
            "plan_cycle_gates",
            lambda *_a, **_k: _ruff_gate_plan(autofix=autofix),
        )
        seen: list[dict[str, object]] = []

        def _spy(*args: Any, **kwargs: Any) -> Any:
            seen.append(dict(kwargs))
            return gates.run_cycle_gates(*args, **kwargs)

        monkeypatch.setattr(commit, "run_cycle_gates", _spy)
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("fix.py", UNSORTED_SOURCE)]
        )

        out, _ = _run_loop(runner, worktree, session_id=f"s-{name}")

        assert out.status != "blocked", out
        return worktree, seen

    def test_the_fix_commit_is_ruff_clean(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree, seen = self._run(
            make_git_repo, monkeypatch, "wt-autofix-first", autofix=True
        )

        assert [call["autofix_first"] for call in seen] == [True]
        assert git_in(worktree, "show", "HEAD:fix.py") + "\n" == AUTOFIXED_SOURCE
        assert ruff_is_clean(worktree)

    def test_without_a_declared_autofix_the_commit_is_unchanged(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree, _ = self._run(
            make_git_repo, monkeypatch, "wt-autofix-none", autofix=False
        )

        assert git_in(worktree, "show", "HEAD:fix.py") + "\n" == UNSORTED_SOURCE
        assert not ruff_is_clean(worktree)
