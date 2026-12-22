"""Tests for ``cw.git_head``: HEAD read from files, compared with real git (#4230).

The oracle is git itself: every case that git can answer is compared with
``git branch --show-current`` / ``git rev-parse HEAD`` in the same directory.
The module exists so ``sessions_lock`` holders launch no subprocess, so every
non-reftable case also fails on any ``Popen``.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

from cw.git_head import read_branch, read_head_sha
from cw.worktree import _git as worktree_git
from tests._shared.git_repos import commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_REFTABLE_HEAD = "ref: refs/heads/.invalid\n"


def _read_without_subprocess(
    monkeypatch: pytest.MonkeyPatch, path: Path
) -> tuple[str | None, str | None]:
    """``(read_branch, read_head_sha)`` with every subprocess launch refused."""

    def _boom(*_a: object, **_k: object) -> None:
        msg = "no subprocess allowed"
        raise AssertionError(msg)

    with monkeypatch.context() as patched:
        patched.setattr(subprocess, "Popen", _boom)
        return read_branch(path), read_head_sha(path)


def _git_answers(path: Path) -> tuple[str | None, str]:
    return (
        git_in(path, "branch", "--show-current") or None,
        git_in(path, "rev-parse", "HEAD"),
    )


def _on_branch(repo: Path) -> Path:
    git_in(repo, "checkout", "-b", "dev/x")
    commit_tracked_file(repo, "sub/dir/f.py")
    return repo


def _linked_worktree(repo: Path) -> Path:
    wt = repo.parent / "linked"
    git_in(repo, "worktree", "add", "-b", "dev/linked", str(wt))
    commit_tracked_file(wt, "linked.py")
    return wt


def _detached(repo: Path) -> Path:
    git_in(_on_branch(repo), "checkout", "--detach")
    return repo


def _packed(repo: Path) -> Path:
    git_in(_on_branch(repo), "pack-refs", "--all")
    assert not (repo / ".git/refs/heads/dev/x").exists()
    return repo


def _packed_linked_worktree(repo: Path) -> Path:
    wt = _linked_worktree(repo)
    git_in(repo, "pack-refs", "--all")
    return wt


def _loose_over_packed(repo: Path) -> Path:
    _packed(repo)
    commit_tracked_file(repo, "newer.py")
    assert (repo / ".git/refs/heads/dev/x").is_file()
    return repo


def _subdirectory(repo: Path) -> Path:
    return _on_branch(repo) / "sub" / "dir"


def _symlinked_subdirectory(repo: Path) -> Path:
    """git walks up from the physical directory, not the link's parent."""
    link = repo.parent / "link"
    link.symlink_to(_subdirectory(repo), target_is_directory=True)
    return link


@pytest.mark.parametrize(
    "arrange",
    [
        _on_branch,
        _linked_worktree,
        _detached,
        _packed,
        _packed_linked_worktree,
        _loose_over_packed,
        _subdirectory,
        _symlinked_subdirectory,
    ],
)
def test_matches_git(
    arrange: Callable[[Path], Path],
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = arrange(make_git_repo("repo"))

    assert _read_without_subprocess(monkeypatch, path) == _git_answers(path)


def test_unborn_branch_has_a_name_and_no_sha(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo("repo")
    git_in(repo, "checkout", "--orphan", "dev/unborn")
    git_in(repo, "pack-refs", "--all")
    assert git_in(repo, "branch", "--show-current") == "dev/unborn"

    assert _read_without_subprocess(monkeypatch, repo) == ("dev/unborn", None)


def test_unborn_branch_without_packed_refs(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo("repo")
    git_in(repo, "checkout", "--orphan", "dev/unborn")
    assert not (repo / ".git/packed-refs").exists()

    assert _read_without_subprocess(monkeypatch, repo) == ("dev/unborn", None)


@pytest.mark.parametrize(
    "pointer", ["gitdir: /nonexistent\n", "gitdir: /a\0b\n", "garbage\n", ""], ids=repr
)
def test_bad_git_pointer_is_unmeasurable(
    pointer: str, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _linked_worktree(make_git_repo("repo"))
    (wt / ".git").write_text(pointer, encoding="utf-8")

    assert _read_without_subprocess(monkeypatch, wt) == (None, None)


def test_no_repository_is_unmeasurable(
    ancestor_free_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _read_without_subprocess(monkeypatch, ancestor_free_dir) == (None, None)


@pytest.mark.parametrize(
    "head", ["", "garbage\n", "abc123\n", "ref: refs/heads/a\0b\n"], ids=repr
)
def test_garbage_head_has_no_sha(
    head: str, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short or malformed HEAD is never returned as a sha."""
    repo = make_git_repo("repo")
    (repo / ".git/HEAD").write_text(head, encoding="utf-8")

    assert _read_without_subprocess(monkeypatch, repo)[1] is None


def test_head_outside_refs_heads_names_no_branch(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo("repo")
    sha = git_in(repo, "rev-parse", "HEAD")
    git_in(repo, "update-ref", "refs/other/x", sha)
    (repo / ".git/HEAD").write_text("ref: refs/other/x\n", encoding="utf-8")

    assert _read_without_subprocess(monkeypatch, repo) == (None, sha)


def test_garbage_loose_ref_has_no_sha(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _on_branch(make_git_repo("repo"))
    (repo / ".git/refs/heads/dev/x").write_text("garbage\n", encoding="utf-8")

    assert _read_without_subprocess(monkeypatch, repo) == ("dev/x", None)


def test_unreadable_loose_ref_never_yields_the_packed_value(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a missing loose ref may fall back: the packed value can be older."""
    repo = _packed(make_git_repo("repo"))
    (repo / ".git/refs/heads/dev/x").mkdir(parents=True)

    assert _read_without_subprocess(monkeypatch, repo) == ("dev/x", None)


def test_non_utf8_ref_name_does_not_hide_the_other_packed_refs(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git ref name is bytes: one foreign name must not void every lookup."""
    repo = _packed(make_git_repo("repo"))
    sha = git_in(repo, "rev-parse", "HEAD")
    with (repo / ".git/packed-refs").open("ab") as packed:
        packed.write(sha.encode() + b" refs/heads/zz-\xff\n")

    assert _read_without_subprocess(monkeypatch, repo) == ("dev/x", sha)


def test_unreadable_head_is_unmeasurable(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_git_repo("repo")
    (repo / ".git/HEAD").unlink()
    (repo / ".git/HEAD").mkdir()

    assert _read_without_subprocess(monkeypatch, repo) == (None, None)


class TestReftableFallback:
    """HEAD is a stub in a reftable repo, so each question asks git once."""

    @staticmethod
    def _reftable(make_git_repo: Callable[..., Path]) -> Path:
        repo = make_git_repo("repo")
        (repo / ".git/HEAD").write_text(_REFTABLE_HEAD, encoding="utf-8")
        return repo

    @staticmethod
    def _answer(
        monkeypatch: pytest.MonkeyPatch, result: subprocess.CompletedProcess[str]
    ) -> list[list[str]]:
        calls: list[list[str]] = []

        def _run(argv: list[str], **_k: object) -> subprocess.CompletedProcess[str]:
            assert argv[0] == "git"
            calls.append(argv[1:])
            return result

        monkeypatch.setattr(worktree_git.subprocess, "run", _run)
        return calls

    def test_each_reader_makes_its_one_git_call(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = self._reftable(make_git_repo)
        done = subprocess.CompletedProcess([], 0, stdout="answer\n", stderr="")
        calls = self._answer(monkeypatch, done)

        assert read_branch(repo) == "answer"
        assert calls == [["branch", "--show-current"]]
        calls.clear()
        assert read_head_sha(repo) == "answer"
        assert calls == [["rev-parse", "HEAD"]]

    @pytest.mark.parametrize(("code", "stdout"), [(128, "HEAD\n"), (0, "\n")])
    def test_failed_or_empty_rev_parse_is_none(
        self,
        code: int,
        stdout: str,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = self._reftable(make_git_repo)
        done = subprocess.CompletedProcess([], code, stdout=stdout, stderr="")
        self._answer(monkeypatch, done)

        assert read_head_sha(repo) is None

    def test_missing_git_is_none(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = self._reftable(make_git_repo)

        def _boom(*_a: object, **_k: object) -> None:
            msg = "git not found"
            raise OSError(msg)

        monkeypatch.setattr(worktree_git.subprocess, "run", _boom)

        assert read_branch(repo) is None
        assert read_head_sha(repo) is None
