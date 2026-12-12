"""Tests for cw.branch_git_facts — the git metadata behind stage results."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING
from unittest.mock import DEFAULT, MagicMock, patch

import pytest

from cw._git import run_git
from cw.branch_git_facts import GIT_FACTS_TIMEOUT_SECONDS, git_facts
from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = pytest.mark.platform_sensitive


# ----------------------------------------------------------------------
# #1487 — git_facts delegates numstat parsing to cw.worktree
# ----------------------------------------------------------------------


def test_git_facts_counts_files_and_lines_via_shared_parser(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """Regression pin: git_facts still totals numstat after the parser extraction."""
    worktree = make_git_repo("wt-1487-facts")
    git_in(worktree, "remote", "add", "origin", str(worktree))
    git_in(worktree, "fetch", "origin", "main")
    git_in(worktree, "checkout", "-b", "dev/1487-facts")
    for i in range(2):
        (worktree / f"f{i}.txt").write_text("a\nb\nc\n", encoding="utf-8")
    git_in(worktree, "add", "-A")
    git_in(worktree, "commit", "-m", "two files")

    facts = git_facts(worktree, "main")

    assert facts["files"] == 2
    assert facts["lines_actual"] == 6
    assert facts["fork_point"]


def test_git_facts_and_compute_branch_diff_scope_agree(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """Both scope producers must report identical numbers for the same repo state."""
    from cw.worktree import compute_branch_diff_scope

    worktree = make_git_repo("wt-1487-agree")
    git_in(worktree, "remote", "add", "origin", str(worktree))
    git_in(worktree, "fetch", "origin", "main")
    git_in(worktree, "checkout", "-b", "dev/1487-agree")
    (worktree / "only.txt").write_text("x\ny\n", encoding="utf-8")
    git_in(worktree, "add", "-A")
    git_in(worktree, "commit", "-m", "one file")

    facts = git_facts(worktree, "main")
    measured = compute_branch_diff_scope(worktree, "main")

    assert measured is not None
    assert (facts["files"], facts["lines_actual"]) == (
        measured["files"],
        measured["lines_actual"],
    )


def _branch_with_one_commit(make_git_repo: Callable[[str], Path], name: str) -> Path:
    """A repo with origin/main fetched and one commit on a feature branch."""
    worktree = make_git_repo(name)
    git_in(worktree, "remote", "add", "origin", str(worktree))
    git_in(worktree, "fetch", "origin", "main")
    git_in(worktree, "checkout", "-b", f"dev/{name}")
    (worktree / "one.txt").write_text("x\n", encoding="utf-8")
    git_in(worktree, "add", "-A")
    git_in(worktree, "commit", "-m", "one file")
    return worktree


def test_git_facts_passes_a_timeout_to_every_git_call(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """All four git calls (rev-parse, merge-base, log, diff) carry the bound."""
    worktree = _branch_with_one_commit(make_git_repo, "wt-2565-timeout")
    spy = MagicMock(wraps=run_git)

    with patch("cw.branch_git_facts.run_git", spy):
        facts = git_facts(worktree, "main")

    assert facts["commits"]
    assert [c.kwargs.get("timeout") for c in spy.call_args_list] == [
        GIT_FACTS_TIMEOUT_SECONDS
    ] * 4


@pytest.mark.parametrize("subcommand", ["rev-parse", "merge-base", "log", "diff"])
def test_git_facts_propagates_timeout_expired(
    subcommand: str,
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """A hung git call raises out of git_facts, merge-base included.

    merge-base's ``CalledProcessError`` is suppressed (no fork point); its
    timeout is not, since elapsed time is no evidence about the fork point.
    """
    worktree = _branch_with_one_commit(make_git_repo, f"wt-2565-hang-{subcommand}")

    def _hang_on(argv: list[str], **_kwargs: object) -> object:
        if subcommand in argv:
            raise subprocess.TimeoutExpired(argv, GIT_FACTS_TIMEOUT_SECONDS)
        return DEFAULT

    hanging = MagicMock(wraps=run_git, side_effect=_hang_on)

    with (
        patch("cw.branch_git_facts.run_git", hanging),
        pytest.raises(subprocess.TimeoutExpired),
    ):
        git_facts(worktree, "main")


def test_git_facts_failed_merge_base_reads_as_no_fork_point(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """A failed ``merge-base`` (no ``origin/<base>`` ref) is not an error."""
    worktree = make_git_repo("wt-no-origin")

    facts = git_facts(worktree, "main")

    assert facts["fork_point"] == ""
    assert facts["commits"] == []
    assert facts["files"] == 0
    assert facts["lines_actual"] == 0
