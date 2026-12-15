"""Tests for ``cw.merge_probe`` (#2979): the read-only default-merge probe."""

from __future__ import annotations

import subprocess
import time
from typing import TYPE_CHECKING

import pytest

from cw import merge_probe
from cw.merge_probe import (
    PROBE_TIMEOUT_SECONDS,
    merge_tree,
    probe_default_merge,
)
from tests._shared.base_branch_builders import patch_git_bounded
from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path


def _commit(repo: Path, files: Mapping[str, str], message: str) -> str:
    """Write *files* under *repo*, commit them, and return the new HEAD sha."""
    for relpath, content in files.items():
        path = repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git_in(repo, "add", "--", relpath)
    git_in(repo, "commit", "-m", message)
    return git_in(repo, "rev-parse", "HEAD")


def _diverged(
    make_git_repo: Callable[..., Path],
    *,
    base: Mapping[str, str],
    branch: Mapping[str, str],
    main: Mapping[str, str],
) -> Path:
    """A repo on ``feature`` whose ``origin/main`` moved on after the fork.

    ``origin/main`` is a local tracking ref set with ``update-ref`` so no
    remote is needed: the probe reads the ref, never fetches it.
    """
    repo = make_git_repo("repo")
    _commit(repo, base, "base")
    git_in(repo, "checkout", "-b", "feature")
    _commit(repo, branch, "branch change")
    git_in(repo, "checkout", "main")
    _commit(repo, main, "main change")
    git_in(repo, "update-ref", "refs/remotes/origin/main", "main")
    git_in(repo, "checkout", "feature")
    return repo


def _snapshot(repo: Path) -> tuple[str, str]:
    return git_in(repo, "status", "--porcelain"), git_in(repo, "ls-files", "-s")


class TestProbeStates:
    def test_up_to_date_when_main_is_already_merged(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        git_in(repo, "merge", "--no-edit", "origin/main")

        probe = probe_default_merge(repo, "main")

        assert probe.state == "up_to_date"
        assert probe.base_sha == git_in(repo, "rev-parse", "origin/main")
        assert probe.conflicted_files == ()

    def test_clean_for_a_disjoint_change(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )

        assert probe_default_merge(repo, "main").state == "clean"

    def test_clean_for_an_overlapping_textually_clean_change(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"shared.txt": "one\ntwo\nthree\nfour\nfive\n"},
            branch={"shared.txt": "ONE\ntwo\nthree\nfour\nfive\n"},
            main={"shared.txt": "one\ntwo\nthree\nfour\nFIVE\n"},
        )

        assert probe_default_merge(repo, "main").state == "clean"

    def test_conflict_names_sorted_files_including_odd_paths(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        odd = "sp ace é.txt"
        repo = _diverged(
            make_git_repo,
            base={"z.txt": "base\n", odd: "base\n", "ok.txt": "ok\n"},
            branch={"z.txt": "branch\n", odd: "branch\n"},
            main={"z.txt": "main\n", odd: "main\n", "ok.txt": "OK\n"},
        )
        before = _snapshot(repo)

        probe = probe_default_merge(repo, "main")

        assert probe.state == "conflict"
        assert probe.conflicted_files == (odd, "z.txt")
        assert _snapshot(repo) == before
        assert not (repo / ".git" / "MERGE_HEAD").exists()

    def test_probe_leaves_index_and_worktree_untouched_on_clean(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        before = _snapshot(repo)
        head = git_in(repo, "rev-parse", "HEAD")

        probe_default_merge(repo, "main")

        assert _snapshot(repo) == before
        assert git_in(repo, "rev-parse", "HEAD") == head

    def test_union_driver_changelog_is_clean(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """The spike: ``merge-tree`` honours ``CHANGELOG.md merge=union``."""
        repo = _diverged(
            make_git_repo,
            base={
                ".gitattributes": "CHANGELOG.md merge=union\n",
                "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n",
            },
            branch={"CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n- branch\n"},
            main={"CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n- main\n"},
        )

        assert probe_default_merge(repo, "main").state == "clean"
        git_in(repo, "merge", "--no-edit", "origin/main")
        assert "- branch" in (repo / "CHANGELOG.md").read_text(encoding="utf-8")


class TestProbeUnavailable:
    def test_unresolvable_base(self, make_git_repo: Callable[..., Path]) -> None:
        repo = make_git_repo("repo")

        probe = probe_default_merge(repo, "main")

        assert probe.state == "unavailable"
        assert probe.base_sha is None
        assert "origin/main does not resolve" in probe.detail

    def test_oserror(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("repo")

        def _raise(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            msg = "no git"
            raise OSError(msg)

        monkeypatch.setattr(merge_probe, "run_git", _raise)

        probe = probe_default_merge(repo, "main")

        assert probe.state == "unavailable"
        assert "could not run" in probe.detail

    def test_timeout_and_every_call_is_bounded(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        real = merge_probe.run_git
        timeouts: list[object] = []

        def _record(
            argv: list[str],
            *,
            cwd: Path | None = None,
            timeout: float | None = None,
            **_rest: object,
        ) -> subprocess.CompletedProcess[str]:
            timeouts.append(timeout)
            if argv[0] == "merge-tree":
                raise subprocess.TimeoutExpired(["git", *argv], 10.0)
            return real(argv, cwd=cwd, capture_output=True, timeout=timeout)

        monkeypatch.setattr(merge_probe, "run_git", _record)

        probe = probe_default_merge(repo, "main")

        assert probe.state == "unavailable"
        assert "timed out" in probe.detail
        assert probe.base_sha is not None
        assert timeouts == [PROBE_TIMEOUT_SECONDS] * 3

    @pytest.mark.parametrize("returncode", [2, 128, 129])
    def test_merge_tree_error_exit(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        returncode: int,
    ) -> None:
        """rc>=2, including git < 2.38 rejecting ``--write-tree`` (129)."""
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        real = merge_probe.run_git

        def _fake(
            argv: list[str],
            *,
            cwd: Path | None = None,
            timeout: float | None = None,
            **_rest: object,
        ) -> subprocess.CompletedProcess[str]:
            if argv[0] == "merge-tree":
                return subprocess.CompletedProcess(
                    ["git", *argv], returncode, "", "error: unknown option\n"
                )
            return real(argv, cwd=cwd, capture_output=True, timeout=timeout)

        monkeypatch.setattr(merge_probe, "run_git", _fake)

        probe = probe_default_merge(repo, "main")

        assert probe.state == "unavailable"
        assert f"exited {returncode}: error: unknown option" in probe.detail

    def test_merge_base_error_exit(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        real = merge_probe.run_git

        def _fake(
            argv: list[str],
            *,
            cwd: Path | None = None,
            timeout: float | None = None,
            **_rest: object,
        ) -> subprocess.CompletedProcess[str]:
            if argv[0] == "merge-base":
                return subprocess.CompletedProcess(["git", *argv], 128, "", "")
            return real(argv, cwd=cwd, capture_output=True, timeout=timeout)

        monkeypatch.setattr(merge_probe, "run_git", _fake)

        probe = probe_default_merge(repo, "main")

        assert probe.state == "unavailable"
        assert "merge-base exited 128: no output" in probe.detail


class TestMergeTree:
    def test_clean_returns_the_tree_oid_without_trailing_nul(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        git_in(repo, "merge", "--no-edit", "origin/main")

        found = merge_tree(repo, "HEAD^1", "HEAD^2")

        assert found.status == "clean"
        assert found.tree == git_in(repo, "rev-parse", "HEAD^{tree}")

    def test_conflict_returns_the_conflict_list(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"s.txt": "base\n"},
            branch={"s.txt": "branch\n"},
            main={"s.txt": "main\n"},
        )

        found = merge_tree(repo, "HEAD", "origin/main")

        assert found.status == "conflict"
        assert found.conflicted_files == ("s.txt",)
        assert found.tree is not None

    def test_timeout_is_unavailable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("repo")

        def _timeout(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(["git"], 1.0)

        monkeypatch.setattr(merge_probe, "run_git", _timeout)

        found = merge_tree(repo, "HEAD", "HEAD", timeout=1.0)

        assert found.status == "unavailable"
        assert found.detail == "git merge-tree timed out after 1s"

    def test_unreadable_output_is_unavailable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("repo")

        def _garbage(argv: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(["git", *argv], 0, "not-an-oid\n", "")

        monkeypatch.setattr(merge_probe, "run_git", _garbage)

        assert merge_tree(repo, "HEAD", "HEAD").status == "unavailable"


class TestFalseConflictIsNotReproduced:
    """S5: a merge git would not write itself is never reproduced (fail-closed)."""

    def test_hand_edited_clean_merge_tree_differs(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        git_in(repo, "merge", "--no-commit", "--no-ff", "origin/main")
        (repo / "a.txt").write_text("hand edit\n", encoding="utf-8")
        git_in(repo, "add", "a.txt")
        git_in(repo, "commit", "--no-edit")

        found = merge_tree(repo, "HEAD^1", "HEAD^2")

        assert found.status == "clean"
        assert found.tree != git_in(repo, "rev-parse", "HEAD^{tree}")

    def test_strategy_option_merge_over_a_real_conflict_is_not_reproduced(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"s.txt": "base\n"},
            branch={"s.txt": "branch\n"},
            main={"s.txt": "main\n"},
        )
        git_in(repo, "merge", "--no-edit", "-X", "ours", "origin/main")

        found = merge_tree(repo, "HEAD^1", "HEAD^2")

        assert found.status == "conflict"


class TestPublicHelpers:
    """``resolve_base``, ``git_bounded`` and ``GitFailedError`` are public (#3190)."""

    def test_resolve_base_returns_the_sha(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )

        sha = merge_probe.resolve_base(repo, "main", PROBE_TIMEOUT_SECONDS)

        assert sha == git_in(repo, "rev-parse", "origin/main")

    def test_resolve_base_raises_when_absent(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_git_repo("repo")

        with pytest.raises(merge_probe.GitFailedError, match="does not resolve"):
            merge_probe.resolve_base(repo, "main", PROBE_TIMEOUT_SECONDS)

    def test_git_bounded_maps_a_timeout(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("repo")

        def _timeout(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            cmd = "git status"
            raise subprocess.TimeoutExpired(cmd, 2.0)

        monkeypatch.setattr(merge_probe, "run_git", _timeout)

        with pytest.raises(merge_probe.GitFailedError, match="timed out after 2s"):
            merge_probe.git_bounded(repo, ["status"], 2.0)

    def test_git_bounded_maps_an_oserror(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("repo")

        def _raise(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
            msg = "no git"
            raise OSError(msg)

        monkeypatch.setattr(merge_probe, "run_git", _raise)

        with pytest.raises(merge_probe.GitFailedError, match="could not run: no git"):
            merge_probe.git_bounded(repo, ["status"], 2.0)

    def test_docstring_keeps_the_leaf_rule_and_names_the_script(self) -> None:
        doc = " ".join((merge_probe.__doc__ or "").split())

        assert "The module is a leaf: it imports only :mod:`cw._git`." in doc
        assert "``.claude/scripts/check_changelog_frozen.py``" in doc
        assert "public for ``cw.changelog_sync``" in doc

    def test_the_old_private_names_are_gone(self) -> None:
        for name in ("_GitFailedError", "_resolve_base", "_git"):
            assert not hasattr(merge_probe, name), name


class TestHeadKeyword:
    """The ``head=`` keyword: merge ``origin/<base>`` into an arbitrary ref."""

    def test_already_merged_tests_ancestry_of_the_given_head(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        main_sha = git_in(repo, "rev-parse", "origin/main")
        git_in(repo, "branch", "epic", "origin/main")

        assert merge_probe.already_merged(repo, main_sha, 5.0, head="epic") is True
        assert merge_probe.already_merged(repo, main_sha, 5.0, head="feature") is False

    def test_probe_up_to_date_when_head_already_has_main(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        git_in(repo, "merge", "--no-edit", "origin/main")
        # HEAD is the pre-merge tip, which lacks main; "feature" has main merged.
        git_in(repo, "checkout", "-q", "-b", "third", "HEAD~1")

        probe = probe_default_merge(repo, "main", head="feature")

        assert probe.state == "up_to_date"

    def test_probe_conflict_against_a_named_head(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"shared.txt": "base\n"},
            branch={"shared.txt": "feature\n"},
            main={"shared.txt": "main\n"},
        )
        fork = git_in(repo, "merge-base", "feature", "origin/main")
        git_in(repo, "checkout", "-q", "-b", "disjoint", fork)
        _commit(repo, {"d.txt": "d\n"}, "disjoint change")
        # HEAD (disjoint) merges cleanly with main; the named head "feature" conflicts.

        conflict = probe_default_merge(repo, "main", head="feature")

        assert conflict.state == "conflict"
        assert conflict.conflicted_files == ("shared.txt",)

    def test_probe_clean_against_a_named_head(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"shared.txt": "base\n"},
            branch={"shared.txt": "feature\n"},
            main={"shared.txt": "main\n"},
        )
        git_in(repo, "checkout", "-q", "-b", "third")

        fork = git_in(repo, "merge-base", "feature", "origin/main")
        git_in(repo, "checkout", "-q", "-b", "disjoint", fork)
        disjoint_sha = _commit(repo, {"d.txt": "d\n"}, "disjoint change")
        git_in(repo, "checkout", "-q", "third")
        # HEAD (third = feature tip) conflicts with main; the named head is clean.
        clean = probe_default_merge(repo, "main", head=disjoint_sha)
        assert clean.state == "clean"

    def test_unresolvable_head_is_unavailable(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )

        probe = probe_default_merge(repo, "main", head="no-such-ref")

        assert probe.state == "unavailable"

    def test_default_call_argv_is_unchanged(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"a.txt": "a\n"},
            branch={"b.txt": "b\n"},
            main={"c.txt": "c\n"},
        )
        main_sha = git_in(repo, "rev-parse", "origin/main")
        calls = patch_git_bounded(monkeypatch, merge_probe)

        probe_default_merge(repo, "main")

        argvs = [argv for argv, _ in calls]
        assert ["merge-base", "--is-ancestor", main_sha, "HEAD"] in argvs
        assert [
            "merge-tree",
            "--write-tree",
            "--no-messages",
            "--name-only",
            "-z",
            "HEAD",
            main_sha,
        ] in argvs

    def test_head_call_leaves_the_worktree_and_index_untouched(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = _diverged(
            make_git_repo,
            base={"shared.txt": "base\n"},
            branch={"shared.txt": "feature\n"},
            main={"shared.txt": "main\n"},
        )
        git_in(repo, "checkout", "-q", "-b", "third")
        before = _snapshot(repo)
        head_before = git_in(repo, "rev-parse", "HEAD")

        probe_default_merge(repo, "main", head="feature")

        assert _snapshot(repo) == before
        assert git_in(repo, "rev-parse", "HEAD") == head_before


_PRE_COMMIT_STDOUT = (
    "CHANGELOG.md released sections frozen....Failed\n"
    "- hook id: changelog-frozen\n"
    "- exit code: 1\n"
    "\n"
    "check_changelog_frozen: 2 violation(s) (since v1.0.0):\n"
    "  [entry_outside_unreleased] v1.2.0: x\n"
    "  [entry_outside_unreleased] v1.1.0: y\n"
)


#: Captured from ``pre-commit run`` in this repo: the five hooks declared ahead of
#: ``changelog-frozen``, in order, as they print when they pass or are skipped.
_PRE_COMMIT_OK_LINES = (
    "ruff (legacy alias)......................................................Passed\n"
    "ruff format..............................................................Passed\n"
    "mypy.....................................................................Passed\n"
    "Lint GitHub Actions workflow files...................(no files to check)Skipped\n"
    "uv.lock in sync with pyproject.toml..................(no files to check)Skipped\n"
)
_FAILED_STATUS = (
    "CHANGELOG.md released sections frozen....................................Failed"
)
_VIOLATION_ROWS = tuple(
    f"  [entry_outside_unreleased] v{version}: untagged `## [{version}]` (line {line}):"
    " more than one untagged version heading (2)"
    for version, line in (("1.2.0", 9), ("1.1.0", 15))
)


class TestFailureDetail:
    """``failure_detail`` (#4070): the default is unchanged."""

    def test_include_output_drops_non_failing_status_lines(self) -> None:
        report = "\n".join(
            [
                _FAILED_STATUS,
                "- hook id: changelog-frozen",
                "- exit code: 1",
                "",
                "check_changelog_frozen: 2 violation(s) (since v1.0.0):",
                *_VIOLATION_ROWS,
            ]
        )
        stderr = f"{_PRE_COMMIT_OK_LINES}{report}\n"
        result = subprocess.CompletedProcess(["git"], 1, "", stderr)

        detail = merge_probe.failure_detail("commit", result, include_output=True)

        assert detail.splitlines()[0] == f"git commit exited 1: {_FAILED_STATUS}"
        assert detail.splitlines()[-2:] == list(_VIOLATION_ROWS)
        assert "Passed" not in detail
        assert "Skipped" not in detail

    def test_default_is_the_first_stderr_line(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, "", "a\nb\n")
        assert merge_probe.failure_detail("commit", result) == "git commit exited 1: a"

    def test_default_with_no_stderr_says_no_output(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, "", "")
        assert (
            merge_probe.failure_detail("commit", result)
            == "git commit exited 1: no output"
        )

    def test_default_ignores_stdout(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, _PRE_COMMIT_STDOUT, "")
        assert (
            merge_probe.failure_detail("commit", result)
            == "git commit exited 1: no output"
        )

    def test_default_is_capped_at_200(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, "", "x" * 500)
        assert len(merge_probe.failure_detail("commit", result)) == 200

    def test_include_output_keeps_stdout_lines_and_drops_info(self) -> None:
        result = subprocess.CompletedProcess(
            ["git"],
            1,
            _PRE_COMMIT_STDOUT,
            "[INFO] Checking merge-conflict files only.\n",
        )
        detail = merge_probe.failure_detail("commit", result, include_output=True)
        assert "[INFO]" not in detail
        assert "  [entry_outside_unreleased] v1.2.0: x" in detail
        assert "  [entry_outside_unreleased] v1.1.0: y" in detail
        assert detail.startswith("git commit exited 1: ")

    def test_include_output_puts_stderr_before_stdout(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, "out-line\n", "err-line\n")
        detail = merge_probe.failure_detail("merge", result, include_output=True)
        assert detail == "git merge exited 1: err-line\nout-line"

    def test_include_output_drops_blank_lines_and_keeps_indentation(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, "\n   indented\n\n", "")
        detail = merge_probe.failure_detail("commit", result, include_output=True)
        assert detail == "git commit exited 1:    indented"

    def test_include_output_with_nothing_left_says_no_output(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, "[INFO] only\n", "")
        detail = merge_probe.failure_detail("commit", result, include_output=True)
        assert detail == "git commit exited 1: no output"

    def test_include_output_is_capped_at_the_output_limit(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, "y" * 2000 + "\n", "")
        detail = merge_probe.failure_detail("commit", result, include_output=True)
        assert len(detail) == merge_probe.OUTPUT_DETAIL_LIMIT == 800

    def test_include_output_drops_a_passing_hooks_whole_block(self) -> None:
        """A verbose pass prints ``- hook id:`` after its status line (#4070)."""
        stderr = (
            "gitleaks.................................................Passed\n"
            "- hook id: gitleaks\n"
            "- duration: 0.05s\n"
            f"{_FAILED_STATUS}\n"
            "- hook id: changelog-frozen\n"
            "- exit code: 1\n"
            f"{_VIOLATION_ROWS[0]}\n"
        )
        result = subprocess.CompletedProcess([], 1, "", stderr)

        detail = merge_probe.failure_detail("commit", result, include_output=True)

        assert "gitleaks" not in detail
        assert "duration" not in detail
        assert detail.splitlines()[-1] == _VIOLATION_ROWS[0]

    def test_include_output_strips_ansi_colour_from_status_lines(self) -> None:
        stderr = (
            "gitleaks................................................."
            "\x1b[42mPassed\x1b[m\n"
            "- hook id: gitleaks\n"
            "changelog-frozen.........................................."
            "\x1b[41mFailed\x1b[m\n"
            f"{_VIOLATION_ROWS[0]}\n"
        )
        result = subprocess.CompletedProcess([], 1, "", stderr)

        detail = merge_probe.failure_detail("commit", result, include_output=True)

        assert "\x1b" not in detail
        assert "gitleaks" not in detail
        assert detail.splitlines()[0] == (
            f"git commit exited 1: changelog-frozen{'.' * 42}Failed"
        )
        assert detail.splitlines()[-1] == _VIOLATION_ROWS[0]

    def test_a_passing_block_does_not_swallow_stdout_lines(self) -> None:
        result = subprocess.CompletedProcess(
            [],
            1,
            "CONFLICT (content): x\n",
            "ruff....................................................Passed\n",
        )
        detail = merge_probe.failure_detail("merge", result, include_output=True)
        assert detail == "git merge exited 1: CONFLICT (content): x"

    @pytest.mark.parametrize(
        "diagnostic",
        [
            "commit-msg: subject must start with a type",
            "error: gpg failed to sign the data",
            "fatal: cannot lock ref 'HEAD'",
        ],
    )
    @pytest.mark.parametrize("verbose", [False, True])
    def test_a_diagnostic_after_a_passing_hook_is_kept_on_the_same_stream(
        self, diagnostic: str, verbose: bool
    ) -> None:
        """A passing hook's suppression ends with its own block (#4070)."""
        passed = "ruff...................................................Passed\n"
        if verbose:
            passed += "- hook id: ruff\n- duration: 0.05s\n\nall good\n\n"
        result = subprocess.CompletedProcess([], 1, "", f"{passed}{diagnostic}\n")

        detail = merge_probe.failure_detail("commit", result, include_output=True)

        assert detail == f"git commit exited 1: {diagnostic}"

    def test_a_skipped_hook_does_not_hide_a_later_diagnostic(self) -> None:
        stderr = (
            "ruff.............................(no files to check)Skipped\n"
            "- hook id: ruff\n"
            "fatal: nope\n"
        )
        result = subprocess.CompletedProcess([], 1, "", stderr)

        detail = merge_probe.failure_detail("commit", result, include_output=True)

        assert detail == "git commit exited 1: fatal: nope"

    def test_a_passing_hooks_output_section_is_dropped_to_the_next_blank_line(
        self,
    ) -> None:
        stderr = (
            "gitleaks.................................................Passed\n"
            "- hook id: gitleaks\n"
            "- duration: 0.05s\n"
            "\n"
            "no leaks found\n"
            "scanned 3 commits\n"
            "\n"
            "fatal: after the block\n"
        )
        result = subprocess.CompletedProcess([], 1, "", stderr)

        detail = merge_probe.failure_detail("commit", result, include_output=True)

        assert detail == "git commit exited 1: fatal: after the block"

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("ruff....Passed", merge_probe.HookStatus.PASSED),
            ("ruff...(no files to check)Skipped", merge_probe.HookStatus.SKIPPED),
            ("ruff....Failed", merge_probe.HookStatus.FAILED),
            ("ruff....Unknown", None),
            ("- hook id: ruff", None),
        ],
    )
    def test_hook_status_classifies_a_status_line(
        self, line: str, expected: merge_probe.HookStatus | None
    ) -> None:
        assert merge_probe.hook_status(line) is expected

    def test_only_the_failed_status_is_a_failure(self) -> None:
        failed = {status for status in merge_probe.HookStatus if status.failed}
        assert failed == {merge_probe.HookStatus.FAILED}

    @pytest.mark.parametrize("tail", ["Failed", "x"])
    def test_a_long_dotted_line_is_scanned_in_linear_time(self, tail: str) -> None:
        line = "." * 40_000 + tail
        result = subprocess.CompletedProcess([], 1, "", f"{line}\nrow\n")

        started = time.monotonic()
        detail = merge_probe.failure_detail("commit", result, include_output=True)
        elapsed = time.monotonic() - started

        # The open-ended ``\.{3,}`` form searched a non-matching tail in
        # quadratic time (seconds at this length).
        assert elapsed < 0.5
        assert detail.startswith("git commit exited 1: ....")
