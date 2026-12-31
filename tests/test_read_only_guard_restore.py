"""``cw.read_only_guard._restore``: preserve, audit, restore (#4249, R6-R8, R12).

Real git through ``make_git_repo``. Each case drives the guard end to end and
checks the tree, the ref and the single ``read_only_role.refused`` event.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw._git import git_output
from cw.read_only_guard import (
    ReadOnlyTurnGuard,
    ReadOnlyTurnRefusedError,
    TurnOwner,
    _restore,
    take_snapshot,
)
from tests._shared.git_repos import commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable

_ROLE = "Security Reviewer"


@pytest.fixture
def repo(make_git_repo: Callable[..., Path]) -> Path:
    repo = make_git_repo("wt")
    (repo / ".git" / "info" / "exclude").write_text(".cw/\n", encoding="utf-8")
    git_in(repo, "config", "core.excludesFile", str(repo.parent / "no-global-ignore"))
    commit_tracked_file(repo, "a.py", "x = 1\n")
    commit_tracked_file(repo, "gone.py", "g = 1\n")
    return repo


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _record(_type: Any, payload: dict[str, Any] | None = None, **_: Any) -> None:
        calls.append(payload or {})

    monkeypatch.setattr(_restore, "record_event", _record)
    return calls


def _refuse(
    repo: Path,
    turn: Callable[[], object],
    *,
    tolerated: frozenset[str] = frozenset(),
    refs: list[str] | None = None,
    authored: frozenset[str] = frozenset(),
) -> ReadOnlyTurnRefusedError:
    owner = TurnOwner(
        ticket_id="T-1",
        client="C-1",
        tolerated=tolerated,
        recovery_refs=refs if refs is not None else [],
    )
    guard = owner.guard(repo, _ROLE, authored=authored)
    guard.before()
    with pytest.raises(ReadOnlyTurnRefusedError) as info:
        _run_turn(guard, turn)
    return info.value


def _run_turn(guard: ReadOnlyTurnGuard, turn: Callable[[], object]) -> None:
    try:
        turn()
    finally:
        guard.verify()


def _status(repo: Path) -> str:
    return git_in(repo, "status", "--porcelain", "--untracked-files=all")


def _fail_git(monkeypatch: pytest.MonkeyPatch, subcommand: str) -> None:
    real = git_output

    def _fake(argv: list[str], **kwargs: Any) -> str:
        if subcommand in argv[:2]:
            raise subprocess.CalledProcessError(1, argv, stderr="boom")
        return real(argv, **kwargs)

    monkeypatch.setattr(_restore, "git_output", _fake)


class TestRestore:
    def test_a_commit_is_reset_and_recoverable_from_the_ref(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        start = git_in(repo, "rev-parse", "HEAD")
        refs: list[str] = []
        _refuse(repo, lambda: commit_tracked_file(repo, "b.py", "b = 1\n"), refs=refs)
        assert git_in(repo, "rev-parse", "HEAD") == start
        assert _status(repo) == ""
        assert not (repo / "b.py").exists()
        (ref,) = refs
        assert git_in(repo, "show", f"{ref}:b.py") == "b = 1"
        assert len(events) == 1
        assert events[0]["reset_requested"] is True
        assert events[0]["paths"] == ["b.py"]

    def test_file_changes_and_new_files_are_restored(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        refs: list[str] = []

        def _write() -> None:
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            (repo / "gone.py").unlink()
            (repo / "new.py").write_text("n = 1\n", encoding="utf-8")

        _refuse(repo, _write, refs=refs)
        assert _status(repo) == ""
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert (repo / "gone.py").exists()
        assert not (repo / "new.py").exists()
        git_in(repo, "stash", "apply", refs[0])
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        assert (repo / "new.py").read_text(encoding="utf-8") == "n = 1\n"
        assert events[0]["paths"] == ["a.py", "gone.py", "new.py"]

    def test_staged_new_file_is_removed_from_index_and_worktree(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        def _write() -> None:
            (repo / "new.py").write_text("n = 1\n", encoding="utf-8")
            git_in(repo, "add", "--", "new.py")

        _refuse(repo, _write)
        assert _status(repo) == ""
        assert not (repo / "new.py").exists()
        assert events[0]["paths"] == ["new.py"]

    def test_intent_to_add_file_is_removed_from_index_and_worktree(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        def _write() -> None:
            (repo / "new.py").write_text("n = 1\n", encoding="utf-8")
            git_in(repo, "add", "-N", "--", "new.py")

        _refuse(repo, _write)
        assert _status(repo) == ""
        assert not (repo / "new.py").exists()
        assert events[0]["paths"] == ["new.py"]

    def test_a_commit_plus_uncommitted_changes_are_restored_together(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        start = git_in(repo, "rev-parse", "HEAD")

        def _write() -> None:
            commit_tracked_file(repo, "b.py")
            (repo / "a.py").write_text("x = 9\n", encoding="utf-8")
            (repo / "c.py").write_text("c = 1\n", encoding="utf-8")

        _refuse(repo, _write)
        assert git_in(repo, "rev-parse", "HEAD") == start
        assert _status(repo) == ""
        assert events[0]["paths"] == ["a.py", "b.py", "c.py"]

    def test_a_path_with_glob_characters_is_restored_literally(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        commit_tracked_file(repo, "[ab].py", "k = 1\n")
        commit_tracked_file(repo, "b.py", "keep = 1\n")
        (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

        def _write() -> None:
            (repo / "[ab].py").write_text("k = 2\n", encoding="utf-8")

        _refuse(repo, _write)
        assert (repo / "[ab].py").read_text(encoding="utf-8") == "k = 1\n"
        assert (repo / "b.py").read_text(encoding="utf-8") == "keep = 1\n"
        assert _status(repo) == ""
        assert events[0]["reset_requested"] is True


class TestPreserveAndStop:
    def _assert_untouched(self, event: dict[str, Any], why: str) -> None:
        assert event["ref"] is None
        assert event["reset_requested"] is False
        assert event["why_not"] == why

    def test_pre_dirty_tree_is_untouched(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        (repo / "a.py").write_text("dirty\n", encoding="utf-8")
        _refuse(repo, lambda: (repo / "b.txt").write_text("x", encoding="utf-8"))
        assert (repo / "b.txt").exists()
        self._assert_untouched(events[0], "before_dirty")

    def test_detached_head_is_untouched(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        git_in(repo, "checkout", "-q", "--detach")
        _refuse(repo, lambda: (repo / "b.txt").write_text("x", encoding="utf-8"))
        assert (repo / "b.txt").exists()
        self._assert_untouched(events[0], "detached_head")

    def test_switched_branch_is_untouched(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        _refuse(repo, lambda: git_in(repo, "checkout", "-q", "-b", "other"))
        assert git_in(repo, "branch", "--show-current") == "other"
        self._assert_untouched(events[0], "branch_changed")

    def test_non_descendant_head_is_untouched(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        moved = git_in(repo, "rev-parse", "HEAD~1")
        _refuse(repo, lambda: git_in(repo, "reset", "-q", "--hard", moved))
        assert git_in(repo, "rev-parse", "HEAD") == moved
        self._assert_untouched(events[0], "head_not_descendant")

    def test_a_rewrite_between_the_two_after_snapshots_is_ambiguous(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.read_only_guard import _verify

        real = take_snapshot
        calls: list[int] = []

        def _racing(worktree: Path, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) == 3:  # the second after-snapshot
                (repo / "late.txt").write_text("late", encoding="utf-8")
            return real(worktree, **kwargs)

        monkeypatch.setattr(_verify, "take_snapshot", _racing)
        _refuse(repo, lambda: (repo / "b.txt").write_text("x", encoding="utf-8"))
        assert (repo / "b.txt").exists()
        assert (repo / "late.txt").exists()
        self._assert_untouched(events[0], "after_state_unstable")

    def test_a_change_inside_the_lock_is_ambiguous(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real = take_snapshot

        def _racing(worktree: Path, **kwargs: Any) -> Any:
            (repo / "late.txt").write_text("late", encoding="utf-8")
            return real(worktree, **kwargs)

        monkeypatch.setattr(_restore, "take_snapshot", _racing)
        _refuse(repo, lambda: (repo / "b.txt").write_text("x", encoding="utf-8"))
        assert (repo / "b.txt").exists()
        self._assert_untouched(events[0], "changed_before_restore")

    def test_a_tolerated_edit_before_a_hard_reset_stops(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real = take_snapshot

        def _racing(worktree: Path, **kwargs: Any) -> Any:
            (repo / "kept.txt").write_text("late", encoding="utf-8")
            return real(worktree, **kwargs)

        start = git_in(repo, "rev-parse", "HEAD")
        monkeypatch.setattr(_restore, "take_snapshot", _racing)
        _refuse(
            repo,
            lambda: commit_tracked_file(repo, "b.py", "b = 1\n"),
            tolerated=frozenset({"kept.txt"}),
        )
        assert git_in(repo, "rev-parse", "HEAD") != start
        assert (repo / "kept.txt").read_text(encoding="utf-8") == "late"
        self._assert_untouched(events[0], "changed_before_restore")

    def test_a_tolerated_path_is_never_restored(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        def _write() -> None:
            (repo / "tol.txt").write_text("t", encoding="utf-8")
            (repo / "b.txt").write_text("x", encoding="utf-8")

        _refuse(repo, _write, tolerated=frozenset({"tol.txt"}))
        assert (repo / "tol.txt").read_text(encoding="utf-8") == "t"
        assert not (repo / "b.txt").exists()
        assert events[0]["paths"] == ["b.txt"]

    def test_a_tolerated_path_in_a_moved_head_stops(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        _refuse(
            repo,
            lambda: commit_tracked_file(repo, "tol.txt"),
            tolerated=frozenset({"tol.txt"}),
        )
        assert (repo / "tol.txt").exists()
        self._assert_untouched(events[0], "tolerated_path_at_risk")

    def test_a_hidden_tolerated_edit_survives_a_commit(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        commit_tracked_file(repo, "tol.txt", "before\n")
        git_in(repo, "update-index", "--assume-unchanged", "tol.txt")
        start = git_in(repo, "rev-parse", "HEAD")

        def _write_and_commit() -> None:
            (repo / "tol.txt").write_text("kept edit\n", encoding="utf-8")
            commit_tracked_file(repo, "b.py", "b = 1\n")

        _refuse(repo, _write_and_commit, tolerated=frozenset({"tol.txt"}))

        assert git_in(repo, "rev-parse", "HEAD") != start
        assert (repo / "tol.txt").read_text(encoding="utf-8") == "kept edit\n"
        self._assert_untouched(events[0], "tolerated_path_at_risk")

    def test_a_hidden_tolerated_edit_made_before_the_turn_survives_a_commit(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        commit_tracked_file(repo, "tol.txt", "before\n")
        git_in(repo, "update-index", "--assume-unchanged", "tol.txt")
        (repo / "tol.txt").write_text("mine\n", encoding="utf-8")
        start = git_in(repo, "rev-parse", "HEAD")

        _refuse(
            repo,
            lambda: commit_tracked_file(repo, "b.py", "b = 1\n"),
            tolerated=frozenset({"tol.txt"}),
        )

        assert git_in(repo, "rev-parse", "HEAD") != start
        assert (repo / "tol.txt").read_text(encoding="utf-8") == "mine\n"
        self._assert_untouched(events[0], "tolerated_path_at_risk")

    def test_a_nested_repo_is_unpinnable(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        make_git_repo: Callable[..., Path],
    ) -> None:
        _refuse(repo, lambda: make_git_repo("nested", base=repo))
        assert (repo / "nested" / ".git").exists()
        self._assert_untouched(events[0], "unpinnable_path")


class TestHiddenAndAuthoritativeChanges:
    @pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
    def test_a_hidden_tracked_edit_is_refused_and_preserved(
        self, repo: Path, events: list[dict[str, Any]], flag: str
    ) -> None:
        git_in(repo, "update-index", flag, "a.py")

        _refuse(repo, lambda: (repo / "a.py").write_text("hidden\n", "utf-8"))

        assert (repo / "a.py").read_text(encoding="utf-8") == "hidden\n"
        assert events[0]["why_not"] == "hidden_paths"

    def test_a_hidden_edit_made_before_the_turn_survives_a_commit(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        git_in(repo, "update-index", "--assume-unchanged", "a.py")
        (repo / "a.py").write_text("mine\n", encoding="utf-8")
        start = git_in(repo, "rev-parse", "HEAD")

        _refuse(repo, lambda: commit_tracked_file(repo, "b.py", "b = 1\n"))

        assert git_in(repo, "rev-parse", "HEAD") != start
        assert (repo / "a.py").read_text(encoding="utf-8") == "mine\n"
        assert events[0]["why_not"] == "hidden_paths"

    def test_a_committed_artifact_is_never_reset(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        (repo / ".cw").mkdir()
        (repo / ".cw" / "plan.md").write_text("# plan\n", encoding="utf-8")
        start = git_in(repo, "rev-parse", "HEAD")

        def _commit() -> None:
            (repo / ".cw" / "plan.md").write_text("# new\n", encoding="utf-8")
            git_in(repo, "add", "-f", ".cw/plan.md")
            git_in(repo, "commit", "-qm", "plan")

        _refuse(repo, _commit)

        assert git_in(repo, "rev-parse", "HEAD") != start
        assert (repo / ".cw" / "plan.md").read_text(encoding="utf-8") == "# new\n"
        assert events[0]["why_not"] == "artifact_only"

    def test_a_tracked_artifact_edit_is_never_checked_out(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        (repo / ".cw").mkdir()
        (repo / ".cw" / "plan.md").write_text("# plan\n", encoding="utf-8")
        git_in(repo, "add", "-f", ".cw/plan.md")
        git_in(repo, "commit", "-qm", "plan")

        _refuse(repo, lambda: (repo / ".cw" / "plan.md").write_text("new\n", "utf-8"))

        assert (repo / ".cw" / "plan.md").read_text(encoding="utf-8") == "new\n"
        assert events[0]["why_not"] == "artifact_only"

    def test_a_restore_also_names_a_changed_artifact(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        (repo / ".cw").mkdir()
        (repo / ".cw" / "plan.md").write_text("# plan\n", encoding="utf-8")

        def _write() -> None:
            (repo / ".cw" / "plan.md").write_text("# new\n", encoding="utf-8")
            (repo / "b.txt").write_text("x", encoding="utf-8")

        _refuse(repo, _write)

        assert not (repo / "b.txt").exists()
        assert (repo / ".cw" / "plan.md").read_text(encoding="utf-8") == "# new\n"
        assert events[0]["paths"] == [".cw/plan.md", "b.txt"]

    def test_a_restore_leaves_an_authored_file_in_place(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        draft = repo / ".cw" / "plan-draft.md"
        draft.parent.mkdir()
        draft.write_text("# old\n", encoding="utf-8")

        def _write() -> None:
            draft.write_text("# authored\n", encoding="utf-8")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")

        refused = _refuse(repo, _write, authored=frozenset({".cw/plan-draft.md"}))

        assert refused.restored
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        assert draft.read_text(encoding="utf-8") == "# authored\n"
        assert events[0]["paths"] == ["a.py"]


class TestPinsUntrackedPathsThatHeadHas:
    def test_a_staged_deletion_plus_new_content_is_recoverable(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        refs: list[str] = []

        def _write() -> None:
            git_in(repo, "rm", "-q", "--cached", "a.py")
            (repo / "a.py").write_text("y = 2\n", encoding="utf-8")

        _refuse(repo, _write, refs=refs)

        assert _status(repo) == ""
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 1\n"
        (ref,) = refs
        assert git_in(repo, "show", f"{ref}:a.py") == "y = 2"


class TestFailedPinAndAudit:
    def test_a_failed_update_ref_resets_nothing(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _fail_git(monkeypatch, "update-ref")
        refs: list[str] = []
        _refuse(
            repo,
            lambda: (repo / "a.py").write_text("x = 2\n", encoding="utf-8"),
            refs=refs,
        )
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        assert refs == []
        assert events[0]["failed_step"] == "git update-ref"
        assert events[0]["why_not"] == "pin_failed"
        assert events[0]["ref"] is None

    @pytest.mark.parametrize("subcommand", ["stash", "update-ref"])
    def test_a_failed_pin_leaves_new_files_unstaged(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        subcommand: str,
    ) -> None:
        _fail_git(monkeypatch, subcommand)
        _refuse(repo, lambda: (repo / "new.py").write_text("n\n", encoding="utf-8"))
        assert _status(repo).strip() == "?? new.py"
        assert events[0]["why_not"] == "pin_failed"

    def test_an_empty_stash_leaves_new_files_unstaged(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        real = git_output

        def _fake(argv: list[str], **kwargs: Any) -> str:
            return "" if "stash" in argv[:2] else real(argv, **kwargs)

        monkeypatch.setattr(_restore, "git_output", _fake)
        _refuse(repo, lambda: (repo / "new.py").write_text("n\n", encoding="utf-8"))
        assert _status(repo).strip() == "?? new.py"
        assert events[0]["failed_step"] == "git stash create"

    def test_a_tolerated_new_file_is_not_staged(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        def _turn() -> None:
            (repo / "kept.txt").write_text("k\n", encoding="utf-8")
            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")

        _refuse(repo, _turn, tolerated=frozenset({"kept.txt"}))
        assert _status(repo).strip() == "?? kept.txt"

    def test_a_failed_pin_keeps_an_intent_to_add_entry(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _turn() -> None:
            (repo / "new.py").write_text("n\n", encoding="utf-8")
            git_in(repo, "add", "-N", "new.py")

        _fail_git(monkeypatch, "update-ref")
        _refuse(repo, _turn)
        # " A" (intent-to-add) with the helper's leading space stripped.
        assert _status(repo).strip() == "A new.py"
        assert events[0]["why_not"] == "pin_failed"

    def test_a_failed_unstage_is_only_warned_about(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        real = git_output

        def _fake(argv: list[str], **kwargs: Any) -> str:
            if "update-ref" in argv[:2] or "rm" in argv[:2]:
                raise subprocess.CalledProcessError(1, argv, stderr="boom")
            return real(argv, **kwargs)

        monkeypatch.setattr(_restore, "git_output", _fake)
        _refuse(repo, lambda: (repo / "new.py").write_text("n\n", encoding="utf-8"))
        assert events[0]["failed_step"] == "git update-ref"
        assert "failed to unstage" in caplog.text

    def test_a_failed_audit_keeps_the_ref_and_resets_nothing(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            msg = "inbox locked"
            raise OSError(msg)

        monkeypatch.setattr(_restore, "record_event", _boom)
        refs: list[str] = []
        with caplog.at_level("WARNING"):
            _refuse(
                repo,
                lambda: (repo / "a.py").write_text("x = 2\n", encoding="utf-8"),
                refs=refs,
            )
        assert (repo / "a.py").read_text(encoding="utf-8") == "x = 2\n"
        (ref,) = refs
        assert git_in(repo, "rev-parse", "--verify", ref)
        warning = next(
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("read-only role write refused")
        )
        assert f"ref={ref}" in warning
        assert "failed_step=audit event" in warning

    def test_a_failed_reset_after_the_audit_is_only_in_the_warning(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _fail_git(monkeypatch, "checkout")
        with caplog.at_level("WARNING"):
            _refuse(
                repo, lambda: (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            )
        assert len(events) == 1
        assert events[0]["reset_requested"] is True
        assert any("failed_step=checkout" in r.getMessage() for r in caplog.records)


class TestNeverDeletesAPreexistingFile:
    def _env(self, repo: Path) -> str:
        (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        return git_in(repo, "hash-object", ".env")

    @pytest.mark.parametrize("source", [".gitignore", "info/exclude", "excludesFile"])
    def test_an_ignore_source_change_exposing_dot_env_stops(
        self,
        repo: Path,
        events: list[dict[str, Any]],
        source: str,
    ) -> None:
        global_ignore = repo.parent / "global-ignore"
        global_ignore.write_text(".env\n", encoding="utf-8")
        if source == ".gitignore":
            commit_tracked_file(repo, ".gitignore", ".env\n")
        elif source == "info/exclude":
            (repo / ".git" / "info" / "exclude").write_text(
                ".cw/\n.env\n", encoding="utf-8"
            )
        else:
            git_in(repo, "config", "core.excludesFile", str(global_ignore))
        blob = self._env(repo)
        assert _status(repo) == ""

        def _expose() -> None:
            if source == ".gitignore":
                (repo / ".gitignore").write_text("", encoding="utf-8")
            elif source == "info/exclude":
                (repo / ".git" / "info" / "exclude").write_text(
                    ".cw/\n", encoding="utf-8"
                )
            else:
                global_ignore.write_text("", encoding="utf-8")

        _refuse(repo, _expose)
        assert (repo / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
        assert _blob_absent(repo, blob)
        assert events[0]["why_not"] == "ignore_source_changed"
        assert events[0]["ref"] is None

    @pytest.mark.parametrize("commit", [False, True])
    def test_add_f_of_a_preexisting_ignored_file_stops(
        self, repo: Path, events: list[dict[str, Any]], commit: bool
    ) -> None:
        (repo / ".git" / "info" / "exclude").write_text(
            ".cw/\n.env\n", encoding="utf-8"
        )
        self._env(repo)
        start = git_in(repo, "rev-parse", "HEAD")

        def _force_add() -> None:
            git_in(repo, "add", "-f", ".env")
            if commit:
                git_in(repo, "commit", "-q", "-m", "leak")

        _refuse(repo, _force_add)
        assert (repo / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
        expected_head = start if not commit else git_in(repo, "rev-parse", "HEAD")
        assert git_in(repo, "rev-parse", "HEAD") == expected_head
        assert events[0]["why_not"] == "preexisting_path"
        assert events[0]["ref"] is None

    def test_a_file_under_a_collapsed_ignored_dir_is_protected(
        self, repo: Path, events: list[dict[str, Any]]
    ) -> None:
        (repo / ".git" / "info" / "exclude").write_text(
            ".cw/\nvenv/\n", encoding="utf-8"
        )
        (repo / "venv").mkdir()
        (repo / "venv" / "keep.txt").write_text("k", encoding="utf-8")
        _refuse(repo, lambda: git_in(repo, "add", "-f", "venv/keep.txt"))
        assert (repo / "venv" / "keep.txt").read_text(encoding="utf-8") == "k"
        assert events[0]["why_not"] == "preexisting_path"


def _blob_absent(repo: Path, blob: str) -> bool:
    """Whether *blob* never reached the object database (``cat-file -e`` fails)."""
    try:
        git_in(repo, "cat-file", "-e", blob)
    except subprocess.CalledProcessError:
        return True
    return False


def test_committed_paths_is_empty_for_an_unmoved_head(repo: Path) -> None:
    head = take_snapshot(repo).head
    assert _restore.committed_paths(repo, head, head) == ()
