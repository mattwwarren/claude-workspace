"""Tests for ``cw.branch_ahead`` — commits-ahead-of-default measurement (#1870).

Mirrors ``tests/test_dispatch_branch_freshness.py``'s fixture shape: real
``git`` repos built in ``tmp_path`` via the shared ``make_git_repo`` fixture,
with ``origin`` pointed at the repo itself so ``origin/<default>`` is a
resolvable ref without a network.

The contract under test is three-valued, which is the whole reason this module
exists separately from ``branch_freshness``: ``0`` ("measured, nothing ahead" —
the gate fires), a positive int ("measured, real work present"), and ``None``
("unmeasurable" — the gate fails open). Every failure mode below asserts
``None``, never ``0``, because conflating the two would park every ticket whose
worktree git state cannot be read.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest

from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    import os
    from collections.abc import Callable
    from pathlib import Path

_BRANCH = "dev/1870"
_FILE = "work.txt"


def _write_commit(repo: Path, name: str, body: str, message: str) -> None:
    """Write *body* to *name* under *repo* and commit it."""
    (repo / name).write_text(body, encoding="utf-8")
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-m", message)


def _seed_repo(make_git_repo: Callable[..., Path], name: str) -> Path:
    """Self-origin repo with a resolvable ``origin/main`` and a ``dev/1870`` branch.

    The branch is created at the ``origin/main`` tip and carries no commits of
    its own — the zero-diff shape this ticket exists to catch. Callers that
    want an ahead branch commit onto it afterwards.
    """
    repo = make_git_repo(name)
    git_in(repo, "remote", "add", "origin", str(repo))
    _write_commit(repo, _FILE, "base\n", "seed")
    git_in(repo, "fetch", "origin", "main")
    git_in(repo, "checkout", "-b", _BRANCH)
    return repo


def _seed_linked_worktree_with_side(
    make_git_repo: Callable[..., Path], name: str, tmp_path: Path
) -> tuple[Path, Path]:
    """#4053: a real linked worktree plus a ``side`` branch whose commit a clean
    ``git merge --no-commit`` can take, so ``MERGE_HEAD`` is left set in the
    linked worktree's own admin directory."""
    repo = _seed_repo(make_git_repo, name)
    git_in(repo, "checkout", "-b", "side")
    _write_commit(repo, "side.txt", "side\n", "side")
    git_in(repo, "checkout", _BRANCH)
    wt = tmp_path / f"{name}-wt"
    git_in(repo, "worktree", "add", "--detach", str(wt), _BRANCH)
    return repo, wt


class TestCommitsAheadOfDefault:
    def test_branch_with_no_commits_measures_zero(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#1870 reproduction: a branch at the origin/main tip is ahead by 0."""
        from cw.branch_ahead import commits_ahead_of_default

        repo = _seed_repo(make_git_repo, "ba-empty")

        assert commits_ahead_of_default(repo, "main") == 0

    def test_branch_with_commits_measures_the_count(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """A real branch reports its own commit count, never 0."""
        from cw.branch_ahead import commits_ahead_of_default

        repo = _seed_repo(make_git_repo, "ba-ahead")
        _write_commit(repo, _FILE, "first\n", "branch work 1")
        _write_commit(repo, _FILE, "second\n", "branch work 2")

        assert commits_ahead_of_default(repo, "main") == 2

    def test_missing_worktree_path_is_unmeasurable(self, tmp_path: Path) -> None:
        """None and a non-existent path resolve to None ("unmeasurable"), not 0."""
        from cw.branch_ahead import commits_ahead_of_default

        assert commits_ahead_of_default(None, "main") is None
        assert commits_ahead_of_default(tmp_path / "nope", "main") is None

    def test_missing_origin_ref_is_unmeasurable(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """No origin/<default> ref at all → rev-list exits non-zero → None."""
        from cw.branch_ahead import commits_ahead_of_default

        repo = make_git_repo("ba-no-origin")

        assert commits_ahead_of_default(repo, "main") is None

    def test_git_failure_is_unmeasurable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing git binary (OSError) is swallowed into None, never raised."""
        from cw import branch_ahead as ba_mod

        repo = _seed_repo(make_git_repo, "ba-oserror")

        def boom(*args: str, cwd: object, check: bool = True) -> None:
            msg = "git not found"
            raise OSError(msg)

        monkeypatch.setattr(ba_mod, "_run_git", boom)

        assert ba_mod.commits_ahead_of_default(repo, "main") is None

    def test_non_numeric_count_is_unmeasurable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A malformed rev-list count is unmeasurable, not a crash and not 0."""
        import subprocess as sp

        from cw import branch_ahead as ba_mod

        repo = _seed_repo(make_git_repo, "ba-garbage")

        def garbage(
            *args: str, cwd: object, check: bool = True
        ) -> sp.CompletedProcess[str]:
            return sp.CompletedProcess(args=list(args), returncode=0, stdout="huh\n")

        monkeypatch.setattr(ba_mod, "_run_git", garbage)

        assert ba_mod.commits_ahead_of_default(repo, "main") is None


class TestCurrentHeadSha:
    """#2123: the worktree's own HEAD sha, for the review-staleness gate.

    Same fail-open-on-measurement-failure contract as
    ``commits_ahead_of_default`` above — every unresolvable state returns
    ``None``, never a partial or guessed sha. The *consumer* of this helper
    (``dispatch.review_gates._should_gate_for_review_staleness``) is the piece
    that treats ``None`` as fail-CLOSED; the measurement itself stays
    three-valued and opinion-free, matching its sibling.
    """

    def test_returns_the_real_head_sha(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """The measured value is exactly what ``git rev-parse HEAD`` reports."""
        from cw.branch_ahead import current_head_sha

        repo = _seed_repo(make_git_repo, "chs-real")
        _write_commit(repo, _FILE, "work\n", "branch work")

        assert current_head_sha(repo) == git_in(repo, "rev-parse", "HEAD")

    def test_missing_worktree_path_is_unmeasurable(self, tmp_path: Path) -> None:
        """None and a non-existent path resolve to None, never to a sha."""
        from cw.branch_ahead import current_head_sha

        assert current_head_sha(None) is None
        assert current_head_sha(tmp_path / "nope") is None

    def test_non_git_directory_is_unmeasurable(self, tmp_path: Path) -> None:
        """A real directory that is not a git repo → non-zero exit → None."""
        from cw.branch_ahead import current_head_sha

        plain = tmp_path / "not-a-repo"
        plain.mkdir()

        assert current_head_sha(plain) is None

    def test_git_failure_is_unmeasurable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing git binary (OSError) is swallowed into None, never raised."""
        from cw import branch_ahead as ba_mod

        repo = _seed_repo(make_git_repo, "chs-oserror")

        def boom(*args: str, cwd: object, check: bool = True) -> None:
            msg = "git not found"
            raise OSError(msg)

        monkeypatch.setattr(ba_mod, "_run_git", boom)

        assert ba_mod.current_head_sha(repo) is None

    def test_empty_stdout_is_unmeasurable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A zero-exit git that printed nothing yields None, never ``""``.

        An empty string would compare unequal to every real sentinel sha and
        read as a *mismatch* at the gate rather than as "unmeasurable" — the
        two park for the same reason today, but conflating them would hide
        which one actually happened.
        """
        import subprocess as sp

        from cw import branch_ahead as ba_mod

        repo = _seed_repo(make_git_repo, "chs-empty")

        def blank(
            *args: str, cwd: object, check: bool = True
        ) -> sp.CompletedProcess[str]:
            return sp.CompletedProcess(args=list(args), returncode=0, stdout="\n")

        monkeypatch.setattr(ba_mod, "_run_git", blank)

        assert ba_mod.current_head_sha(repo) is None


def _seed_conflicting_merge(make_git_repo: Callable[..., Path], name: str) -> Path:
    """Leave *name* mid-merge: ``git merge origin/main`` stopped on a conflict.

    ``main`` and ``dev/1870`` each rewrite the same line of ``_FILE``, so the
    merge cannot auto-resolve and git leaves ``MERGE_HEAD`` behind -- the state
    a FINALIZE pre-push refresh leaves when it hands a conflict back to IMPL.
    """
    repo = _seed_repo(make_git_repo, name)
    _write_commit(repo, _FILE, "branch side\n", "branch work")
    git_in(repo, "checkout", "main")
    _write_commit(repo, _FILE, "main side\n", "main work")
    git_in(repo, "fetch", "origin", "main")
    git_in(repo, "checkout", _BRANCH)
    with pytest.raises(subprocess.CalledProcessError):
        git_in(repo, "merge", "origin/main")
    return repo


class TestMergeInProgress:
    """#2421: whether a merge is still mid-flight (``MERGE_HEAD`` resolves).

    Same three-valued, fail-open-never-raise contract as its two siblings:
    ``True``/``False`` are measurements and ``None`` is "unmeasurable". The
    *consumer* (``dispatch.impl_gates``) decides that ``None`` fails closed.
    """

    def test_no_merge_in_progress_measures_false(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        from cw.branch_ahead import merge_in_progress

        repo = _seed_repo(make_git_repo, "mip-clean")

        assert merge_in_progress(repo) is False

    def test_conflicting_merge_measures_true(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """The #2421 incident shape: a conflicted merge, resolved and staged
        but never committed, still leaves ``MERGE_HEAD`` set."""
        from cw.branch_ahead import merge_in_progress

        repo = _seed_conflicting_merge(make_git_repo, "mip-conflict")
        (repo / _FILE).write_text("resolved\n", encoding="utf-8")
        git_in(repo, "add", _FILE)

        assert merge_in_progress(repo) is True

    def test_committed_merge_measures_false(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """Committing the resolution concludes the merge and clears MERGE_HEAD."""
        from cw.branch_ahead import merge_in_progress

        repo = _seed_conflicting_merge(make_git_repo, "mip-committed")
        (repo / _FILE).write_text("resolved\n", encoding="utf-8")
        git_in(repo, "add", _FILE)
        git_in(repo, "commit", "--no-edit")

        assert merge_in_progress(repo) is False

    def test_missing_worktree_is_unmeasurable(self, tmp_path: Path) -> None:
        """None and a non-existent path resolve to None, never to False."""
        from cw.branch_ahead import merge_in_progress

        assert merge_in_progress(None) is None
        assert merge_in_progress(tmp_path / "nope") is None

    def test_non_repository_is_unmeasurable(self, tmp_path: Path) -> None:
        """A fatal git probe failure is not a measured clean merge state."""
        from cw.branch_ahead import merge_in_progress

        assert merge_in_progress(tmp_path) is None

    def test_linked_worktree_mid_merge_measures_true_then_false(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        """#4053: a linked worktree keeps MERGE_HEAD in its own admin dir, found
        through the ``.git`` pointer file. Committing the merge clears it."""
        from cw.branch_ahead import merge_in_progress

        _repo, wt = _seed_linked_worktree_with_side(
            make_git_repo, "mip-linked", tmp_path
        )
        git_in(wt, "merge", "--no-commit", "--no-ff", "side")

        assert merge_in_progress(wt) is True

        git_in(wt, "commit", "--no-edit")

        assert merge_in_progress(wt) is False

    def test_measurement_runs_no_subprocess(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#4053: the measurement is a filesystem read, safe under sessions_lock."""
        from cw.branch_ahead import merge_in_progress

        repo = _seed_repo(make_git_repo, "mip-nosub")
        assert merge_in_progress(repo) is False

        def boom(*args: object, **kwargs: object) -> None:
            msg = "subprocess launched"
            raise AssertionError(msg)

        monkeypatch.setattr(subprocess, "Popen", boom)

        assert merge_in_progress(repo) is False

    def test_stale_gitdir_pointer_is_unmeasurable(self, tmp_path: Path) -> None:
        """A ``.git`` file naming a git directory that no longer exists is
        unmeasurable (None), never a measured False."""
        from cw.branch_ahead import merge_in_progress

        wt = tmp_path / "stale"
        wt.mkdir()
        (wt / ".git").write_text(
            "gitdir: /nonexistent/worktrees/stale\n", encoding="utf-8"
        )

        assert merge_in_progress(wt) is None

    def test_garbage_dot_git_file_is_unmeasurable(self, tmp_path: Path) -> None:
        from cw.branch_ahead import merge_in_progress

        wt = tmp_path / "garbage"
        wt.mkdir()
        (wt / ".git").write_text("not a gitdir pointer\n", encoding="utf-8")

        assert merge_in_progress(wt) is None

    def test_relative_gitdir_pointer_resolves(self, tmp_path: Path) -> None:
        """A relative ``gitdir:`` target joins to the ``.git`` file's directory."""
        from cw.branch_ahead import merge_in_progress

        wt = tmp_path / "rel"
        admin = wt / "admin"
        admin.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: admin\n", encoding="utf-8")

        assert merge_in_progress(wt) is False

        (admin / "MERGE_HEAD").write_text("c" * 40 + "\n", encoding="utf-8")

        assert merge_in_progress(wt) is True

    def test_filesystem_read_error_is_unmeasurable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An OSError from the MERGE_HEAD probe is swallowed into None."""
        from pathlib import Path as _Path

        from cw.branch_ahead import merge_in_progress

        repo = _seed_repo(make_git_repo, "mip-oserror")
        real_stat = _Path.stat

        def boom(self: _Path, **kwargs: bool) -> os.stat_result:
            if self.name == "MERGE_HEAD":
                msg = "unreadable"
                raise OSError(msg)
            return real_stat(self, **kwargs)

        monkeypatch.setattr(_Path, "stat", boom)

        assert merge_in_progress(repo) is None

    def test_probe_error_swallowed_by_is_file_is_unmeasurable(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#4053: Python 3.14's ``Path.is_file`` turns every ``OSError`` into
        False, so an unreadable MERGE_HEAD must not measure as no merge."""
        from pathlib import Path as _Path

        from cw.branch_ahead import merge_in_progress

        repo = _seed_repo(make_git_repo, "mip-swallowed")
        merge_head = repo / ".git" / "MERGE_HEAD"
        real_is_file = _Path.is_file
        real_stat = _Path.stat

        def swallowing_is_file(self: _Path, **kwargs: bool) -> bool:
            if self == merge_head:
                return False
            return real_is_file(self, **kwargs)

        def denied_stat(self: _Path, **kwargs: bool) -> os.stat_result:
            if self == merge_head:
                msg = "permission denied"
                raise PermissionError(msg)
            return real_stat(self, **kwargs)

        monkeypatch.setattr(_Path, "is_file", swallowing_is_file)
        monkeypatch.setattr(_Path, "stat", denied_stat)

        assert merge_in_progress(repo) is None

    @pytest.mark.parametrize(
        ("method", "denied"),
        [("exists", "wt"), ("is_dir", "wt/.git"), ("is_dir", "admin")],
        ids=["worktree", "dot-git", "pointed-git-dir"],
    )
    def test_permission_error_while_resolving_is_unmeasurable(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        method: str,
        denied: str,
    ) -> None:
        """#4053: an unsearchable path at any resolution step is None, not a raise.

        Python 3.13's ``Path.exists``/``is_dir`` propagate ``PermissionError``.
        The error is forced by patching so the test does not depend on the uid.
        """
        from pathlib import Path as _Path

        from cw.branch_ahead import merge_in_progress

        wt = tmp_path / "wt"
        admin = tmp_path / "admin"
        wt.mkdir()
        admin.mkdir()
        (wt / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
        assert merge_in_progress(wt) is False

        target = tmp_path / denied
        real = getattr(_Path, method)

        def boom(self: _Path) -> bool:
            if self == target:
                msg = "permission denied"
                raise PermissionError(msg)
            return bool(real(self))

        monkeypatch.setattr(_Path, method, boom)

        assert merge_in_progress(wt) is None
