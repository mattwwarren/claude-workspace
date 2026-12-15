"""Tests for cw.stage_verification.impl_feedback: the live-PR bind and the merge
    (#3061).

``gh`` is a scripted ``FakeGhCli`` answering with unpolished, observed-shape
payloads (sparse, null-riddled); git is real and sandboxed.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.merge_probe import MergeProbe, MergeTreeResult
from cw.models import TicketTask
from cw.models.review_feedback import ReviewFeedback
from cw.stage_verification.impl_block import IMPL_FAILED, ImplBlock
from cw.stage_verification.impl_feedback import (
    STALE_PREFIX,
    MergeOutcome,
    abort_merge,
    merge_default_on_conflict,
    probe_default_branch,
    untracked_clobbers,
    verify_entry_bindings,
    verify_review_feedback,
    verify_scope_retry,
)
from tests._codex_review_helpers import (
    _seed_conflicting_cherry_pick,
    fresh_impl_repo,
)
from tests._shared.git_repos import (
    commit_tracked_file,
    git_in,
    leave_conflicting_merge,
    push_commit_to_origin,
    seed_shared_base,
)
from tests._shared.scope_park_builders import (
    RECOVERY_BRANCH,
    build_recovery_park,
    recover_park,
)
from tests._shared.secret_cut_cases import CUT_LEAK_MARKER, CUT_SECRET_CASES
from tests._tool_fakes import FakeGhCli

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.native_daemon import FakeNativeDaemonClient
    from tests._shared.scope_park_builders import RecoveryPark

_BRANCH = "dev/T-1"
_REPO = "o/r"
_PR = 7
_URL = "https://github.com/o/r/pull/7"
_LOCAL_BYTES = b"SECRET=local\n"


@pytest.fixture
def repo(make_git_repo: Callable[..., Path]) -> Path:
    worktree, _origin = fresh_impl_repo(make_git_repo, "fb-wt", _BRANCH)
    return worktree


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGhCli:
    return FakeGhCli().install(monkeypatch)


def _task(repo: Path, **fb: Any) -> TicketTask:
    sha = git_in(repo, "rev-parse", "HEAD")
    feedback = ReviewFeedback(
        repo=fb.get("repo", _REPO),
        pr_number=fb.get("pr_number", _PR),
        reviewed_sha=fb.get("reviewed_sha", sha),
        captured_at=datetime(2026, 11, 1, tzinfo=UTC),
        report="red",
    )
    return TicketTask(
        ticket_id="T-1", client="test", branch=_BRANCH, review_feedback=feedback
    )


def _script(repo: Path, gh: FakeGhCli, **pr: Any) -> None:
    sha = git_in(repo, "rev-parse", "HEAD")
    view = {
        "headRefName": _BRANCH,
        "headRefOid": sha,
        "headRepository": {"nameWithOwner": _REPO},
        "number": _PR,
        "url": _URL,
        **pr,
    }
    gh.reply("repo", "view", stdout=json.dumps({"nameWithOwner": _REPO}))
    gh.reply("pr", "view", stdout=json.dumps(view))


def _stale(block: ImplBlock | None) -> None:
    assert block is not None
    assert block.reason == IMPL_FAILED
    assert block.details.startswith(STALE_PREFIX)


class TestVerifyReviewFeedback:
    def test_rows_without_feedback_skip_the_bind(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        task = TicketTask(ticket_id="T-1", client="test")
        assert verify_review_feedback(task, repo) is None
        assert gh.records == []

    def test_passes_when_everything_matches(self, repo: Path, gh: FakeGhCli) -> None:
        _script(repo, gh)
        assert verify_review_feedback(_task(repo), repo) is None

    def test_gh_called_with_url_ref_and_worktree_cwd_and_no_cached_record(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _script(repo, gh)
        verify_review_feedback(_task(repo), repo)
        assert [r.argv for r in gh.records] == [
            ["gh", "repo", "view", "--json", "nameWithOwner"],
            [
                "gh",
                "pr",
                "view",
                _URL,
                "--json",
                "number,headRefOid,headRefName,url",
            ],
        ]
        assert all(r.cwd == repo for r in gh.records)

    def test_repo_mismatch(self, repo: Path, gh: FakeGhCli) -> None:
        _script(repo, gh)
        gh.reply("repo", "view", stdout=json.dumps({"nameWithOwner": "x/y"}))
        _stale(verify_review_feedback(_task(repo), repo))

    @pytest.mark.parametrize(
        "override",
        [
            {"number": 8},
            {"url": "https://github.com/o/r/pull/8"},
            {"headRefOid": "b" * 40},
            {"headRefName": "dev/other"},
            {"number": None, "url": None},
            {"headRefOid": None},
        ],
    )
    def test_pr_view_mismatch_fails_closed(
        self, repo: Path, gh: FakeGhCli, override: dict[str, Any]
    ) -> None:
        _script(repo, gh, **override)
        _stale(verify_review_feedback(_task(repo), repo))

    def test_local_head_differs_from_reviewed_sha(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        reviewed = "c" * 40
        _script(repo, gh, headRefOid=reviewed)
        _stale(verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo))

    def test_detached_head(self, repo: Path, gh: FakeGhCli) -> None:
        _script(repo, gh)
        git_in(repo, "checkout", "--detach")
        _stale(verify_review_feedback(_task(repo), repo))

    def test_unreadable_local_state_fails_closed(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _script(repo, gh)
        boom = subprocess.CalledProcessError(128, "rev-parse")
        with patch("cw.stage_verification.impl_feedback.git_output", side_effect=boom):
            _stale(verify_review_feedback(_task(repo), repo))

    def test_gh_nonzero_exit(self, repo: Path, gh: FakeGhCli) -> None:
        gh.reply("repo", "view", returncode=1, stderr="gh: not logged in")
        _stale(verify_review_feedback(_task(repo), repo))

    def test_pr_view_nonzero_exit(self, repo: Path, gh: FakeGhCli) -> None:
        _script(repo, gh)
        gh.reply("pr", "view", returncode=1, stderr="no PR")
        _stale(verify_review_feedback(_task(repo), repo))

    def test_timeout(self, repo: Path, gh: FakeGhCli) -> None:
        gh.reply("repo", "view", raises=subprocess.TimeoutExpired(cmd="gh", timeout=1))
        _stale(verify_review_feedback(_task(repo), repo))

    def test_malformed_json(self, repo: Path, gh: FakeGhCli) -> None:
        gh.reply("repo", "view", stdout="{not json")
        _stale(verify_review_feedback(_task(repo), repo))

    def test_missing_keys_in_a_sparse_payload(self, repo: Path, gh: FakeGhCli) -> None:
        gh.reply("repo", "view", stdout=json.dumps({"nameWithOwner": _REPO}))
        gh.reply("pr", "view", stdout=json.dumps({"number": _PR}))
        _stale(verify_review_feedback(_task(repo), repo))


_IMPL_FEEDBACK = "cw.stage_verification.impl_feedback"


def _ahead(repo: Path) -> tuple[str, str]:
    """Record ``reviewed_sha``, then commit one file on top: ``(reviewed, head)``."""
    reviewed = git_in(repo, "rev-parse", "HEAD")
    commit_tracked_file(repo, "a.py")
    return reviewed, git_in(repo, "rev-parse", "HEAD")


def _make_dirty(repo: Path, tmp_path: Path, kind: str) -> None:
    """Dirty a strict-descendant worktree; ``_ahead`` has already run."""
    if kind == "modified":
        (repo / "a.py").write_text("changed\n", encoding="utf-8")
    elif kind == "staged":
        (repo / "new.py").write_text("new\n", encoding="utf-8")
        git_in(repo, "add", "new.py")
    elif kind == "untracked":
        (repo / "stray.txt").write_text("stray\n", encoding="utf-8")
    elif kind == "merge":
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        leave_conflicting_merge(repo)
    elif kind == "merge_head_alone":
        # git refuses ``update-ref`` on MERGE_HEAD, so write the pseudo-ref file.
        marker = repo / git_in(repo, "rev-parse", "--git-path", "MERGE_HEAD")
        marker.write_text(git_in(repo, "rev-parse", "HEAD") + "\n", encoding="utf-8")
    elif kind == "cherry_pick":
        _seed_conflicting_cherry_pick(repo)
    else:  # pragma: no cover - guards a typo in a parametrize list
        raise AssertionError(kind)


def _detail(block: ImplBlock | None) -> str:
    _stale(block)
    assert block is not None
    return block.details


class TestResumedAttempt:
    """A clean strict descendant of ``reviewed_sha`` is a resumed attempt (#4354)."""

    def test_strict_descendant_passes_and_logs_one_warning(
        self, repo: Path, gh: FakeGhCli, caplog: pytest.LogCaptureFixture
    ) -> None:
        reviewed = git_in(repo, "rev-parse", "HEAD")
        commit_tracked_file(repo, "a.py")
        commit_tracked_file(repo, "b.py")
        _script(repo, gh, headRefOid=reviewed)
        with caplog.at_level(logging.WARNING, logger=_IMPL_FEEDBACK):
            assert (
                verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo) is None
            )
        records = [r for r in caplog.records if r.name == _IMPL_FEEDBACK]
        assert len(records) == 1
        message = records[0].getMessage()
        assert reviewed in message
        assert "add a.py" in message
        assert "add b.py" in message

    def test_equal_head_logs_no_warning(
        self, repo: Path, gh: FakeGhCli, caplog: pytest.LogCaptureFixture
    ) -> None:
        _script(repo, gh)
        with caplog.at_level(logging.WARNING, logger=_IMPL_FEEDBACK):
            assert verify_review_feedback(_task(repo), repo) is None
        assert [r for r in caplog.records if r.name == _IMPL_FEEDBACK] == []

    def test_equal_head_with_merge_head_still_passes(
        self, repo: Path, gh: FakeGhCli, tmp_path: Path
    ) -> None:
        commit_tracked_file(repo, "clash.py", "mine\n")
        reviewed = git_in(repo, "rev-parse", "HEAD")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        leave_conflicting_merge(repo)
        _script(repo, gh, headRefOid=reviewed)
        assert verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo) is None

    def test_no_ancestry_or_status_git_call_on_equal_head(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _script(repo, gh)
        with (
            patch(f"{_IMPL_FEEDBACK}.is_ancestor") as ancestry,
            patch(f"{_IMPL_FEEDBACK}.capture_cycle_baseline") as baseline,
        ):
            assert verify_review_feedback(_task(repo), repo) is None
        ancestry.assert_not_called()
        baseline.assert_not_called()

    @pytest.mark.parametrize(
        ("kind", "needle"),
        [
            ("modified", "a.py"),
            ("staged", "new.py"),
            ("untracked", "stray.txt"),
            ("merge", "MERGE_HEAD"),
            ("merge_head_alone", "MERGE_HEAD"),
            ("cherry_pick", "CHERRY_PICK_HEAD"),
        ],
    )
    def test_dirty_descendant_is_stale(
        self,
        repo: Path,
        gh: FakeGhCli,
        tmp_path: Path,
        kind: str,
        needle: str,
    ) -> None:
        reviewed, _head = _ahead(repo)
        _make_dirty(repo, tmp_path, kind)
        _script(repo, gh, headRefOid=reviewed)
        detail = _detail(
            verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo)
        )
        assert "worktree is not clean" in detail
        assert needle in detail

    def test_descendant_with_tolerated_dirty_path_passes(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        reviewed, _head = _ahead(repo)
        (repo / "tol.txt").write_text("tolerated\n", encoding="utf-8")
        _script(repo, gh, headRefOid=reviewed)
        task = _task(repo, reviewed_sha=reviewed)
        assert (
            verify_review_feedback(task, repo, tolerated=frozenset({"tol.txt"})) is None
        )

    def test_an_unlisted_dirty_path_beside_a_tolerated_one_is_stale(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        reviewed, _head = _ahead(repo)
        (repo / "tol.txt").write_text("tolerated\n", encoding="utf-8")
        (repo / "stray.txt").write_text("stray\n", encoding="utf-8")
        _script(repo, gh, headRefOid=reviewed)
        task = _task(repo, reviewed_sha=reviewed)
        detail = _detail(
            verify_review_feedback(task, repo, tolerated=frozenset({"tol.txt"}))
        )
        assert "stray.txt" in detail

    def test_verify_entry_bindings_forwards_tolerated(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        reviewed, _head = _ahead(repo)
        (repo / "tol.txt").write_text("tolerated\n", encoding="utf-8")
        _script(repo, gh, headRefOid=reviewed)
        task = _task(repo, reviewed_sha=reviewed)
        assert (
            verify_entry_bindings(task, repo, tolerated=frozenset({"tol.txt"})) is None
        )
        _stale(verify_entry_bindings(task, repo))

    def test_descendant_with_moved_pr_head_is_stale(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        reviewed, _head = _ahead(repo)
        _script(repo, gh, headRefOid="b" * 40)
        detail = _detail(
            verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo)
        )
        assert "live PR head" in detail

    @pytest.mark.parametrize("where", ["pr_ref", "local_branch"])
    def test_descendant_on_wrong_branch_is_stale(
        self, repo: Path, gh: FakeGhCli, where: str
    ) -> None:
        reviewed, _head = _ahead(repo)
        if where == "local_branch":
            git_in(repo, "checkout", "-b", "dev/other")
            _script(repo, gh, headRefOid=reviewed)
        else:
            _script(repo, gh, headRefOid=reviewed, headRefName="dev/other")
        detail = _detail(
            verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo)
        )
        assert "current branch" in detail
        assert "PR head ref" in detail

    def test_detached_descendant_is_stale(self, repo: Path, gh: FakeGhCli) -> None:
        reviewed, _head = _ahead(repo)
        git_in(repo, "checkout", "--detach")
        _script(repo, gh, headRefOid=reviewed)
        detail = _detail(
            verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo)
        )
        assert "HEAD is detached" in detail

    @pytest.mark.parametrize("case", ["moved_pr", "pr_ref", "detached"])
    def test_a_failed_precondition_runs_no_git_probe(
        self, repo: Path, gh: FakeGhCli, case: str
    ) -> None:
        reviewed, _head = _ahead(repo)
        overrides: dict[str, Any] = {"headRefOid": reviewed}
        if case == "moved_pr":
            overrides["headRefOid"] = "b" * 40
        elif case == "pr_ref":
            overrides["headRefName"] = "dev/other"
        else:
            git_in(repo, "checkout", "--detach")
        _script(repo, gh, **overrides)
        with (
            patch(f"{_IMPL_FEEDBACK}.is_ancestor") as ancestry,
            patch(f"{_IMPL_FEEDBACK}.capture_cycle_baseline") as baseline,
        ):
            _stale(verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo))
        ancestry.assert_not_called()
        baseline.assert_not_called()

    def test_head_behind_reviewed_sha_is_stale(self, repo: Path, gh: FakeGhCli) -> None:
        base = git_in(repo, "rev-parse", "HEAD")
        commit_tracked_file(repo, "a.py")
        newer = git_in(repo, "rev-parse", "HEAD")
        git_in(repo, "reset", "--hard", base)
        _script(repo, gh, headRefOid=newer)
        detail = _detail(verify_review_feedback(_task(repo, reviewed_sha=newer), repo))
        assert "local HEAD" in detail
        assert "!= reviewed sha" in detail

    def test_diverged_head_is_stale(self, repo: Path, gh: FakeGhCli) -> None:
        base = git_in(repo, "rev-parse", "HEAD")
        commit_tracked_file(repo, "a.py")
        reviewed = git_in(repo, "rev-parse", "HEAD")
        git_in(repo, "checkout", "-b", "tmp", base)
        commit_tracked_file(repo, "b.py")
        side = git_in(repo, "rev-parse", "HEAD")
        git_in(repo, "checkout", "-B", _BRANCH, side)
        _script(repo, gh, headRefOid=reviewed)
        detail = _detail(
            verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo)
        )
        assert "!= reviewed sha" in detail
        assert "current branch" not in detail

    def test_ancestry_unreadable_is_stale(self, repo: Path, gh: FakeGhCli) -> None:
        reviewed, _head = _ahead(repo)
        _script(repo, gh, headRefOid=reviewed)
        with patch(f"{_IMPL_FEEDBACK}.is_ancestor", return_value=None) as ancestry:
            detail = _detail(
                verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo)
            )
        ancestry.assert_called_once()
        assert "ancestry could not be read" in detail

    @pytest.mark.parametrize(
        "failure",
        [subprocess.CalledProcessError(128, "status"), OSError("no git")],
    )
    def test_dirty_probe_git_failure_is_stale(
        self, repo: Path, gh: FakeGhCli, failure: Exception
    ) -> None:
        reviewed, _head = _ahead(repo)
        _script(repo, gh, headRefOid=reviewed)
        with patch(f"{_IMPL_FEEDBACK}.capture_cycle_baseline", side_effect=failure):
            detail = _detail(
                verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo)
            )
        assert "worktree state could not be read" in detail

    def test_resumed_path_does_not_mutate_worktree(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        reviewed, head = _ahead(repo)
        _script(repo, gh, headRefOid=reviewed)
        before = git_in(repo, "status", "--porcelain")
        assert verify_review_feedback(_task(repo, reviewed_sha=reviewed), repo) is None
        assert git_in(repo, "status", "--porcelain") == before
        assert git_in(repo, "rev-parse", "HEAD") == head


def _origin_default_moves(
    repo: Path, tmp_path: Path, filename: str, content: str = "upstream\n"
) -> None:
    origin = git_in(repo, "remote", "get-url", "origin")
    push_commit_to_origin(Path(origin), "main", tmp_path / "side", filename, content)


def _merge_probed(repo: Path) -> MergeOutcome | ImplBlock:
    """Probe ``main``, then merge the commit the probe saw, as the codex turn does."""
    commit = probe_default_branch(repo, base_branch="main").merge_commit
    assert commit is not None
    return merge_default_on_conflict(repo, base_branch="main", commit=commit)


class TestProbeDefaultBranch:
    def test_fetch_failure_is_friction_and_no_merge(
        self, repo: Path, tmp_path: Path
    ) -> None:
        git_in(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
        outcome = probe_default_branch(repo, base_branch="main")
        assert outcome.needs_merge is False
        assert len(outcome.friction) == 1
        assert outcome.friction[0].startswith("merge_probe_unavailable")

    def test_a_fetch_that_cannot_run_is_friction_and_no_merge(self, repo: Path) -> None:
        timeout = subprocess.TimeoutExpired(cmd="fetch", timeout=1)
        with patch("cw.stage_verification.impl_feedback.run_git", side_effect=timeout):
            outcome = probe_default_branch(repo, base_branch="main")
        assert outcome.needs_merge is False
        assert outcome.friction[0].startswith("merge_probe_unavailable")
        assert "did not run" in outcome.friction[0]

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_a_secret_straddling_the_fetch_cut_never_reaches_the_friction(
        self, repo: Path, secret: str, marker: str
    ) -> None:
        failed = subprocess.CompletedProcess([], 128, "", secret)
        with patch("cw.stage_verification.impl_feedback.run_git", return_value=failed):
            outcome = probe_default_branch(repo, base_branch="main")
        assert CUT_LEAK_MARKER not in outcome.friction[0]
        assert marker in outcome.friction[0]

    def test_up_to_date_does_not_merge(self, repo: Path) -> None:
        outcome = probe_default_branch(repo, base_branch="main")
        assert (outcome.friction, outcome.needs_merge) == ((), False)

    def test_clean_probe_does_not_merge(self, repo: Path, tmp_path: Path) -> None:
        commit_tracked_file(repo, "mine.py", "mine\n")
        git_in(repo, "push", "origin", _BRANCH)
        _origin_default_moves(repo, tmp_path, "theirs.py")
        outcome = probe_default_branch(repo, base_branch="main")
        assert (outcome.friction, outcome.needs_merge) == ((), False)

    def _conflict(self, repo: Path, tmp_path: Path) -> None:
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")

    def test_a_conflict_asks_for_the_merge_and_names_the_files(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """#4145: every conflicting row merges; none blocks before the turn."""
        self._conflict(repo, tmp_path)
        outcome = probe_default_branch(repo, base_branch="main")
        assert outcome.needs_merge is True
        assert outcome.conflicted_files == ("clash.py",)
        assert outcome.friction == ()

    def test_probe_is_read_only(self, repo: Path, tmp_path: Path) -> None:
        self._conflict(repo, tmp_path)
        probe_default_branch(repo, base_branch="main")
        assert git_in(repo, "status", "--porcelain") == ""

    def test_probe_unavailable_after_a_good_fetch_is_friction_and_continues(
        self, repo: Path
    ) -> None:
        unavailable = MergeProbe("unavailable", None, (), "merge-tree too old")
        with patch(
            "cw.stage_verification.impl_feedback.probe_default_merge",
            return_value=unavailable,
        ):
            outcome = probe_default_branch(repo, base_branch="main")
        assert outcome.needs_merge is False
        assert outcome.friction == ("merge_probe_unavailable: merge-tree too old",)

    def test_unavailable_probe_is_friction_and_continues(
        self, repo: Path, tmp_path: Path
    ) -> None:
        git_in(repo, "update-ref", "-d", "refs/remotes/origin/main")
        git_in(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
        outcome = probe_default_branch(repo, base_branch="main")
        assert outcome.needs_merge is False
        assert outcome.friction
        assert all(f.startswith("merge_probe_unavailable") for f in outcome.friction)


class TestMergeDefaultOnConflict:
    def test_merges_leaving_conflicts_and_computes_allowance_and_tree(
        self, repo: Path, tmp_path: Path
    ) -> None:
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        _origin_default_moves(repo, tmp_path, "other.py", "other\n")
        outcome = _merge_probed(repo)
        assert not isinstance(outcome, ImplBlock)
        assert outcome.merge_files == frozenset({"clash.py", "other.py"})
        assert outcome.conflicted == frozenset({"clash.py"})
        assert (repo / ".git" / "MERGE_HEAD").is_file()
        assert git_in(repo, "ls-files", "-u")
        assert git_in(repo, "cat-file", "-t", outcome.growth_tree) == "tree"

    def test_a_non_ascii_merge_path_keeps_gits_quoted_spelling(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """``merge_files`` is spelled as ``cycle_touched_paths`` spells paths."""
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        _origin_default_moves(repo, tmp_path, "café.txt", "accent\n")
        outcome = _merge_probed(repo)
        assert not isinstance(outcome, ImplBlock)
        assert outcome.merge_files == frozenset({"clash.py", '"caf\\303\\251.txt"'})

    def test_an_unmeasurable_merge_is_an_impl_block_and_does_not_merge(
        self, repo: Path
    ) -> None:
        unavailable = MergeTreeResult("unavailable", None, (), "too old")
        with patch(
            "cw.stage_verification.impl_feedback.merge_tree", return_value=unavailable
        ):
            outcome = merge_default_on_conflict(
                repo, base_branch="main", commit=git_in(repo, "rev-parse", "HEAD")
            )
        assert isinstance(outcome, ImplBlock)
        assert "too old" in outcome.details
        assert not (repo / ".git" / "MERGE_HEAD").exists()

    def test_a_merge_git_refuses_to_start_is_an_impl_block(
        self, repo: Path, tmp_path: Path
    ) -> None:
        seed_shared_base(repo, _BRANCH, "clash.py", "base\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        git_in(repo, "fetch", "origin", "main")
        (repo / "clash.py").write_text("uncommitted local\n", encoding="utf-8")
        theirs = git_in(repo, "rev-parse", "origin/main")
        outcome = merge_default_on_conflict(repo, base_branch="main", commit=theirs)
        assert isinstance(outcome, ImplBlock)
        assert outcome.details.startswith("git merge origin/main failed")

    @pytest.mark.parametrize(
        ("ignored", "incoming"),
        [
            (".env", ".env"),
            ("cache", "cache/settings.ini"),
            ("local/.env", "local/.env"),
        ],
    )
    def test_an_ignored_file_the_base_starts_tracking_is_not_overwritten(
        self, repo: Path, tmp_path: Path, ignored: str, incoming: str
    ) -> None:
        """#4145: git replaces an ignored file in a three-way merge, silently."""
        self._ignore_and_write(repo, ignored)
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        side = tmp_path / "side"
        (side / incoming).parent.mkdir(parents=True, exist_ok=True)
        commit_tracked_file(side, incoming, "theirs\n")
        git_in(side, "push", "origin", "main")
        outcome = _merge_probed(repo)
        assert isinstance(outcome, ImplBlock)
        assert outcome.reason == IMPL_FAILED
        assert f"untracked worktree file(s): {ignored}." in outcome.details
        assert outcome.details.endswith(
            "Move or remove them first. Then a plain `cw dev-queue requeue <T> -c"
            " <C>` re-runs IMPL, review feedback included. The one exception is a"
            " row with no review feedback whose open PR it did not adopt and which"
            " already reached REVIEW or FINALIZE. Release that row by hand: merge"
            " the base branch, push, then `cw dev-queue requeue <T> -c <C> --stage"
            " review` (`--stage finalize` on a lane with no review stage)."
        )
        assert (repo / ignored).read_bytes() == _LOCAL_BYTES
        assert not (repo / ".git" / "MERGE_HEAD").exists()

    def test_a_base_rename_onto_an_ignored_path_is_not_overwritten(
        self, repo: Path, tmp_path: Path
    ) -> None:
        self._ignore_and_write(repo, ".env")
        seed_shared_base(repo, _BRANCH, "env.example", "KEY=\n")
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        side = tmp_path / "side"
        git_in(side, "mv", "env.example", ".env")
        git_in(side, "commit", "-m", "rename")
        git_in(side, "push", "origin", "main")
        outcome = _merge_probed(repo)
        assert isinstance(outcome, ImplBlock)
        assert (repo / ".env").read_bytes() == _LOCAL_BYTES
        assert not (repo / ".git" / "MERGE_HEAD").exists()

    def test_a_base_that_advances_after_the_overwrite_check_is_not_merged(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """#4145: the check and the merge read one commit id, not the moving ref.

        A sibling worktree may fetch a newer ``origin/main`` between the two.
        """
        self._ignore_and_write(repo, ".env")
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        checked = probe_default_branch(repo, base_branch="main").merge_commit
        assert checked is not None

        def _check_then_advance(*args: Any, **kwargs: Any) -> list[str] | None:
            found = untracked_clobbers(*args, **kwargs)
            side = tmp_path / "side"
            commit_tracked_file(side, ".env", "theirs\n")
            git_in(side, "push", "origin", "main")
            git_in(repo, "fetch", "origin", "main")
            return found

        with patch(
            "cw.stage_verification.impl_feedback.untracked_clobbers",
            side_effect=_check_then_advance,
        ):
            outcome = merge_default_on_conflict(
                repo, base_branch="main", commit=checked
            )

        assert not isinstance(outcome, ImplBlock)
        assert git_in(repo, "rev-parse", "origin/main") != checked
        assert (repo / ".env").read_bytes() == _LOCAL_BYTES
        assert git_in(repo, "rev-parse", "MERGE_HEAD") == checked
        assert outcome.merge_files == frozenset({"clash.py"})

    def _ignore_and_write(self, repo: Path, name: str) -> None:
        with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as f:
            f.write(f"{name}\n")
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(_LOCAL_BYTES)

    def test_unlistable_merge_writes_block_before_the_merge(
        self, repo: Path, tmp_path: Path
    ) -> None:
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        with patch(
            "cw.stage_verification.impl_feedback.untracked_clobbers",
            return_value=None,
        ):
            outcome = _merge_probed(repo)
        assert isinstance(outcome, ImplBlock)
        assert outcome.details.endswith("could not be listed")
        assert not (repo / ".git" / "MERGE_HEAD").exists()

    def test_a_commit_git_cannot_read_is_an_impl_block(self, repo: Path) -> None:
        outcome = merge_default_on_conflict(repo, base_branch="main", commit="0" * 40)
        assert isinstance(outcome, ImplBlock)
        assert outcome.reason == IMPL_FAILED
        assert outcome.details.startswith("cannot measure the default-branch merge:")
        assert not (repo / ".git" / "MERGE_HEAD").exists()

    @pytest.mark.parametrize(
        "later",
        [
            pytest.param({"clash.py": "mine\n"}, id="merges-cleanly"),
            pytest.param(
                {"clash.py": "mine\n", "second.py": "theirs\n"},
                id="conflicts-elsewhere",
            ),
        ],
    )
    def test_a_base_that_moves_after_the_probe_is_not_merged(
        self, repo: Path, tmp_path: Path, later: dict[str, str]
    ) -> None:
        """#4145: the merge takes the commit that gave the conflict verdict.

        A sibling worktree may fetch a newer ``origin/main`` between the two.
        """
        commit_tracked_file(repo, "second.py", "mine\n")
        commit_tracked_file(repo, "clash.py", "mine\n")
        _origin_default_moves(repo, tmp_path, "clash.py", "theirs\n")
        probe = probe_default_branch(repo, base_branch="main")
        probed = probe.merge_commit
        assert probed is not None
        for name, content in later.items():
            _origin_default_moves(repo, tmp_path, name, content)
        git_in(repo, "fetch", "origin", "main")

        outcome = merge_default_on_conflict(repo, base_branch="main", commit=probed)

        assert not isinstance(outcome, ImplBlock)
        assert git_in(repo, "rev-parse", "origin/main") != probed
        assert git_in(repo, "rev-parse", "MERGE_HEAD") == probed
        assert outcome.conflicted == frozenset(probe.conflicted_files)
        assert outcome.merge_files == frozenset({"clash.py"})


class TestAbortMerge:
    """#4145: only exit 1 means "no merge"; any other answer is reported."""

    def _probe_exits(
        self, monkeypatch: pytest.MonkeyPatch, returncode: int, stderr: str
    ) -> list[list[str]]:
        calls: list[list[str]] = []

        def _fake(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, returncode, "", stderr)

        monkeypatch.setattr("cw.stage_verification.impl_feedback.run_git", _fake)
        return calls

    def test_no_merge_head_is_none_and_aborts_nothing(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = self._probe_exits(monkeypatch, 1, "")
        assert abort_merge(repo) is None
        assert ["merge", "--abort"] not in calls

    @pytest.mark.parametrize("returncode", [128, -9])
    def test_an_unanswered_probe_is_a_redacted_failure(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
    ) -> None:
        secret = "ghp_" + "a" * 36
        calls = self._probe_exits(monkeypatch, returncode, f"fatal: {secret}\n")
        why = abort_merge(repo)
        assert why is not None
        assert f"exited {returncode}" in why
        assert "MERGE_HEAD" in why
        assert secret not in why
        assert ["merge", "--abort"] not in calls


@pytest.fixture
def retried(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    mock_native_daemon: FakeNativeDaemonClient,
) -> RecoveryPark:
    """A real park whose retry is open: worktree, origin and proven base."""
    park = build_recovery_park(tmp_path, make_git_repo, monkeypatch)
    park.bind()
    park.merge_blocker()
    recover_park(park, mock_native_daemon, "retry-original-plan")
    return park


def _boundary(park: RecoveryPark, prefix: str) -> str:
    block = verify_scope_retry(park.row(), park.worktree)
    assert block is not None
    assert block.reason == IMPL_FAILED
    assert block.details.startswith(f"{prefix}: ")
    return block.details


def _base_moves(park: RecoveryPark) -> None:
    git_in(park.repo, "commit", "-q", "--allow-empty", "-m", "later")
    git_in(park.repo, "push", "-q", "origin", "main")


def _origin_head_moves(park: RecoveryPark) -> None:
    git_in(park.worktree, "commit", "-q", "--allow-empty", "-m", "pushed")
    git_in(park.worktree, "push", "-q", "origin", RECOVERY_BRANCH)
    git_in(park.worktree, "reset", "-q", "--hard", park.head)


def _origin_branch_deleted(park: RecoveryPark) -> None:
    git_in(park.repo, "push", "-q", "origin", "--delete", RECOVERY_BRANCH)


def _local_head_moves(park: RecoveryPark) -> None:
    git_in(park.worktree, "commit", "-q", "--allow-empty", "-m", "local")


class TestVerifyScopeRetry:
    """#4042: the codex worker's retry boundary, on a real repository."""

    def test_an_unmoved_head_and_base_hold(self, retried: RecoveryPark) -> None:
        assert verify_scope_retry(retried.row(), retried.worktree) is None
        assert verify_entry_bindings(retried.row(), retried.worktree) is None

    @pytest.mark.parametrize(
        ("move", "named"),
        [
            (_base_moves, "origin refs/heads/main is "),
            (_origin_head_moves, f"origin refs/heads/{RECOVERY_BRANCH} is "),
            (_origin_branch_deleted, f"origin refs/heads/{RECOVERY_BRANCH} is None"),
            (_local_head_moves, "local HEAD is "),
        ],
        ids=["base", "origin-head", "missing-ref", "local-head"],
    )
    def test_a_value_read_and_different_is_stale(
        self,
        retried: RecoveryPark,
        move: Callable[[RecoveryPark], None],
        named: str,
    ) -> None:
        move(retried)

        assert named in _boundary(retried, "scope_retry_stale")

    def test_an_unreachable_origin_is_unreadable(self, retried: RecoveryPark) -> None:
        gone = retried.origin.parent / "no-such-origin"
        git_in(retried.worktree, "remote", "set-url", "origin", str(gone))

        _boundary(retried, "scope_retry_unreadable")

    @pytest.mark.parametrize(
        "failure",
        [subprocess.TimeoutExpired("git", 1), OSError("no git")],
        ids=["timeout", "launch"],
    )
    def test_a_command_that_cannot_run_is_unreadable(
        self, retried: RecoveryPark, failure: Exception
    ) -> None:
        with patch("cw.stage_verification.impl_feedback.run_git", side_effect=failure):
            _boundary(retried, "scope_retry_unreadable")

    def test_an_unreadable_local_head_is_unreadable(
        self, retried: RecoveryPark
    ) -> None:
        with patch(
            "cw.stage_verification.impl_feedback._local_state", return_value=None
        ):
            _boundary(retried, "scope_retry_unreadable")

    def test_a_row_without_an_open_retry_is_not_bound(self, repo: Path) -> None:
        task = TicketTask(ticket_id="T-1", client="test", branch=_BRANCH)

        assert verify_scope_retry(task, repo) is None
        assert verify_entry_bindings(task, repo) is None

    def test_the_retry_is_checked_before_the_feedback(
        self, retried: RecoveryPark, gh: FakeGhCli
    ) -> None:
        row = retried.row()
        row.review_feedback = ReviewFeedback(
            repo=_REPO,
            pr_number=_PR,
            reviewed_sha=retried.head,
            captured_at=datetime(2026, 11, 1, tzinfo=UTC),
            report="red",
        )
        _local_head_moves(retried)

        block = verify_entry_bindings(row, retried.worktree)

        assert block is not None
        assert block.details.startswith("scope_retry_stale")
        assert gh.calls == []
