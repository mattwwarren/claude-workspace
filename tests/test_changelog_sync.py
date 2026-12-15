"""Tests for ``cw.changelog_sync`` (#3190): re-home a hunk a release cut misfiled.

Every scenario is real git (``tests._changelog_cut_helpers.cut_straddle_repo``):
a branch green on the pre-cut base whose ``origin/main`` is the post-cut main.
One test per row of the plan's state/disposition/exit table, plus the CRLF
and mixed-ending cases and the helper-move enforcement test.
"""

from __future__ import annotations

import ast
import contextlib
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw import changelog_sync
from cw._text import redact
from cw.changelog_sync import DISPOSITION_DIRTY_WORKTREE, sync_changelog
from cw.merge_probe import GitFailedError, MergeTreeResult, probe_default_merge
from cw.stage_verification.posted_text import redact_and_cap
from tests import _changelog_cut_helpers, _git_sandbox
from tests._changelog_cut_helpers import (
    CL_BASE,
    CL_BRANCH,
    CL_EXPECTED,
    CL_EXPECTED_POPULATED,
    CL_EXPECTED_TWO,
    CL_MAIN,
    CL_MAIN_POPULATED,
    CL_MAIN_TWO,
    GAMMA,
    RELEASED_1_0_0,
    ReleaseMovedRepo,
    commit_files,
    cut_straddle_repo,
    pyproject,
    two_release_straddle_repo,
)
from tests._shared.git_repos import git_in, init_bare_origin, install_pre_commit_hook

pytestmark = pytest.mark.release_cut

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_TESTS = Path(__file__).resolve().parent
# The pre-commit hook helper sleeps this long holding the commit's stdout.
_HOOK_HELPER_SECONDS = 60
_MOVED = frozenset(
    {
        "TICKET",
        "BRANCH",
        "PREAMBLE",
        "RELEASED_1_0_0",
        "RELEASED_1_1_0",
        "CL_BASE",
        "CL_BRANCH",
        "CL_MAIN",
        "CL_EXPECTED",
        "ReleaseMovedRepo",
        "commit_files",
        "build_release_moved_repo",
    }
)


@pytest.fixture
def straddle(tmp_path: Path, make_git_repo: Callable[..., Path]) -> ReleaseMovedRepo:
    return cut_straddle_repo(tmp_path, make_git_repo)


def _head(repo: Path) -> str:
    return git_in(repo, "rev-parse", "HEAD")


def _state(repo: Path) -> tuple[str, str, str]:
    """HEAD, the index and the worktree status: unchanged means nothing written."""
    return (
        _head(repo),
        git_in(repo, "ls-files", "-s"),
        git_in(repo, "status", "--porcelain"),
    )


def _merge_head(repo: Path) -> bool:
    return (repo / ".git" / "MERGE_HEAD").exists()


def _committed_changelog(repo: Path) -> bytes:
    shown = _git_sandbox.run("show", "HEAD:CHANGELOG.md", cwd=str(repo), text=False)
    assert isinstance(shown.stdout, bytes)
    return shown.stdout


def _released_part(text: str) -> str:
    return text[text.index("## [1.1.0]") :]


def _released_part_from(text: str, version: str) -> str:
    return text[text.index(f"## [{version}]") :]


def _freeze_hook() -> str:
    """A real pre-commit hook: the freeze script under this interpreter."""
    script = _TESTS.parent / ".claude" / "scripts" / "check_changelog_frozen.py"
    return f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))}\n"


_FAILING_HOOK_BODY = (
    "echo '[INFO] Checking merge-conflict files only.' >&2\n"
    "printf '%s\\n' 'CHANGELOG.md released sections frozen....Failed'"
    " '- hook id: changelog-frozen' '- exit code: 1' ''"
    " 'check_changelog_frozen: 2 violation(s) (since v1.0.0):'"
    " '  [entry_outside_unreleased] v1.2.0: x'"
    " '  [entry_outside_unreleased] v1.1.0: y'\n"
    "exit 1\n"
)


# --- moved / created-subsection ----------------------------------------------


def _hooked_fake(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[list[str]], subprocess.CompletedProcess[str] | None],
) -> list[list[str]]:
    """Answer ``changelog_sync.run_git_unbounded`` calls with *respond* first.

    *respond* returns a result, raises, or returns ``None`` to run real git.
    The merge and the commit are the only calls routed here (#4269).
    """
    real = changelog_sync.run_git_unbounded
    calls: list[list[str]] = []

    def _fake(
        argv: Sequence[str], *, cwd: Path | str | None
    ) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        answer = respond(list(argv))
        return real(argv, cwd=cwd) if answer is None else answer

    monkeypatch.setattr(changelog_sync, "run_git_unbounded", _fake)
    return calls


def _hook_says_no(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
    if argv[0] == "commit":
        return subprocess.CompletedProcess(argv, 1, "", "hook said no\n")
    return None


def test_moved_merges_once_and_rehomes_the_bullet(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = cut_straddle_repo(tmp_path, make_git_repo, populated_unreleased=True)
    clone = scenario.clone

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition) == ("moved", None)
    assert result.inserted == (GAMMA,)
    assert result.conflicted_files == ()
    assert result.base_sha == scenario.main_sha
    assert result.head_sha == _head(clone)
    parents = git_in(clone, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1:] == [scenario.branch_sha, scenario.main_sha]
    text = _committed_changelog(clone).decode("utf-8")
    assert text == CL_EXPECTED_POPULATED
    assert _released_part(text) == _released_part(CL_MAIN_POPULATED)
    assert git_in(clone, "status", "--porcelain") == ""
    assert not _merge_head(clone)


def test_created_subsection_matches_the_expected_text(
    straddle: ReleaseMovedRepo,
) -> None:
    result = sync_changelog(straddle.clone, "main")

    assert (result.state, result.disposition, result.inserted) == (
        "moved",
        None,
        (GAMMA,),
    )
    assert _committed_changelog(straddle.clone).decode("utf-8") == CL_EXPECTED


def test_a_second_run_is_clean(straddle: ReleaseMovedRepo) -> None:
    first = sync_changelog(straddle.clone, "main")
    assert first.state == "moved"

    second = sync_changelog(straddle.clone, "main")

    assert (second.state, second.head_sha, second.inserted) == (
        "clean",
        first.head_sha,
        (),
    )


def test_a_git_dir_decoy_does_not_redirect_it(
    straddle: ReleaseMovedRepo,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoy = make_git_repo("decoy")
    decoy_head = _head(decoy)
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))

    result = sync_changelog(straddle.clone, "main")

    monkeypatch.delenv("GIT_DIR")
    assert result.state == "moved"
    assert _head(decoy) == decoy_head
    assert _committed_changelog(straddle.clone).decode("utf-8") == CL_EXPECTED


# --- clean --------------------------------------------------------------------


def test_clean_for_a_branch_that_never_touched_the_changelog(
    straddle: ReleaseMovedRepo,
) -> None:
    clone = straddle.clone
    git_in(clone, "checkout", "-q", "-B", "code-only", straddle.base_sha)
    commit_files(clone, {"src/app.py": "def app():\n    return 3\n"}, "code")
    before = _state(clone)

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition, result.inserted) == ("clean", None, ())
    assert result.head_sha == before[0]
    assert _state(clone) == before


def test_clean_when_origin_base_has_no_changelog(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = make_git_repo("client")
    commit_files(repo, {"src/app.py": "A = 1\n"}, "base")
    init_bare_origin(repo)
    git_in(repo, "push", "-q", "origin", "main")
    git_in(repo, "checkout", "-q", "-b", "feature")
    commit_files(repo, {"src/app.py": "A = 2\n"}, "feature")
    git_in(repo, "checkout", "-q", "main")
    commit_files(repo, {"src/other.py": "B = 1\n"}, "main moves on")
    git_in(repo, "push", "-q", "origin", "main")
    git_in(repo, "checkout", "-q", "feature")
    before = _state(repo)

    result = sync_changelog(repo, "main")

    assert (result.state, result.disposition) == ("clean", None)
    assert _state(repo) == before


def test_a_dirty_tree_with_nothing_to_do_is_still_clean(
    straddle: ReleaseMovedRepo,
) -> None:
    clone = straddle.clone
    git_in(clone, "checkout", "-q", "-B", "code-only", straddle.base_sha)
    commit_files(clone, {"src/app.py": "def app():\n    return 3\n"}, "code")
    (clone / "src" / "other.py").write_text("OTHER = 9\n", encoding="utf-8")

    assert sync_changelog(clone, "main").state == "clean"


# --- refused --------------------------------------------------------------------


def test_up_to_date_misfiled_is_refused(straddle: ReleaseMovedRepo) -> None:
    clone = straddle.clone
    git_in(clone, "merge", "-q", "--no-edit", "origin/main")
    before = _state(clone)
    assert GAMMA in _released_part((clone / "CHANGELOG.md").read_text("utf-8"))

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition) == (
        "refused",
        "changelog_released_section_touched",
    )
    assert result.inserted == ()
    assert _state(clone) == before


def test_a_reworded_merge_base_bullet_is_ambiguous(
    straddle: ReleaseMovedRepo,
) -> None:
    clone = straddle.clone
    reworded = CL_BRANCH.replace("- Beta fix (#2).", "- Beta fix, reworded (#2).")
    commit_files(clone, {"CHANGELOG.md": reworded}, "reword beta")
    before = _state(clone)

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition) == ("refused", "changelog_ambiguous")
    assert "Beta fix" in result.detail
    assert _state(clone) == before


def test_an_edited_released_bullet_is_refused(straddle: ReleaseMovedRepo) -> None:
    clone = straddle.clone
    edited = CL_BRANCH.replace(RELEASED_1_0_0, RELEASED_1_0_0.replace("#0", "#00"))
    commit_files(clone, {"CHANGELOG.md": edited}, "edit 1.0.0")
    before = _state(clone)

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition) == (
        "refused",
        "changelog_released_section_touched",
    )
    assert _state(clone) == before


def test_a_dirty_worktree_is_refused_when_a_move_is_needed(
    straddle: ReleaseMovedRepo,
) -> None:
    clone = straddle.clone
    (clone / "src" / "other.py").write_text("OTHER = 9\n", encoding="utf-8")
    before = _state(clone)

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition) == (
        "refused",
        DISPOSITION_DIRTY_WORKTREE,
    )
    assert DISPOSITION_DIRTY_WORKTREE == "dirty_worktree"
    assert _state(clone) == before
    assert not _merge_head(clone)


def test_mixed_line_endings_are_refused_not_normalised(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    mixed = CL_MAIN.replace("# Changelog\n", "# Changelog\r\n", 1)
    scenario = cut_straddle_repo(tmp_path, make_git_repo, main_changelog=mixed)
    before = _state(scenario.clone)

    result = sync_changelog(scenario.clone, "main")

    assert (result.state, result.disposition) == ("refused", "changelog_unparseable")
    assert "mixed line endings" in result.detail
    assert _state(scenario.clone) == before


def test_a_non_utf8_changelog_is_refused(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.run_git

    def _latin1(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if argv[0] == "show" and kwargs.get("text") is False:
            return subprocess.CompletedProcess(argv, 0, b"\xff\xfe", b"")
        return real(argv, **kwargs)

    monkeypatch.setattr(changelog_sync, "run_git", _latin1)
    before = _state(straddle.clone)

    result = sync_changelog(straddle.clone, "main")

    assert (result.state, result.disposition) == ("refused", "changelog_unparseable")
    assert "UTF-8" in result.detail
    assert _state(straddle.clone) == before


# --- conflict / unavailable ------------------------------------------------------


def test_a_code_conflict_is_conflict(straddle: ReleaseMovedRepo) -> None:
    clone = straddle.clone
    commit_files(clone, {"pyproject.toml": pyproject("1.0.1")}, "bump")
    before = _state(clone)

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition) == ("conflict", None)
    assert result.conflicted_files == ("pyproject.toml",)
    assert "Step 4c.5" in result.detail
    assert _state(clone) == before
    assert not _merge_head(clone)


def test_an_unresolvable_base_is_unavailable(straddle: ReleaseMovedRepo) -> None:
    before = _state(straddle.clone)

    result = sync_changelog(straddle.clone, "nope")

    assert (result.state, result.base_sha) == ("unavailable", None)
    assert result.detail == "origin/nope does not resolve"
    assert result.head_sha == before[0]
    assert _state(straddle.clone) == before


def test_a_failed_commit_aborts_the_merge(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hooked_fake(monkeypatch, _hook_says_no)
    before = _state(straddle.clone)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "git commit exited 1: hook said no" in result.detail
    assert not _merge_head(straddle.clone)
    assert _state(straddle.clone) == before


def test_a_failed_abort_is_named_in_the_detail(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.git_bounded

    def _unlaunchable_commit(
        argv: list[str],
    ) -> subprocess.CompletedProcess[str] | None:
        if argv[0] == "commit":
            msg = "no git"
            raise OSError(msg)
        return None

    def _failing_abort(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["merge", "--abort"]:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: no merge\n")
        return real(worktree, argv, timeout)

    _hooked_fake(monkeypatch, _unlaunchable_commit)
    monkeypatch.setattr(changelog_sync, "git_bounded", _failing_abort)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "git commit could not run: no git" in result.detail
    assert "git merge --abort failed" in result.detail
    git_in(straddle.clone, "merge", "--abort")


def test_unreadable_merge_state_and_failed_abort_names_both(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.git_bounded
    probes: list[list[str]] = []

    def _fake(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[-1] == "MERGE_HEAD":
            probes.append(argv)
            # Probes: before the tag fetch, after it, then the abort's own.
            if len(probes) > 2:
                msg = "git rev-parse timed out after 10s"
                raise GitFailedError(msg)
            return real(worktree, argv, timeout)
        if argv[:2] == ["merge", "--abort"]:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: no merge\n")
        return real(worktree, argv, timeout)

    _hooked_fake(monkeypatch, _hook_says_no)
    monkeypatch.setattr(changelog_sync, "git_bounded", _fake)

    result = sync_changelog(straddle.clone, "main")

    assert len(probes) == 3
    assert result.state == "unavailable"
    assert "could not determine merge state" in result.detail
    assert "git merge --abort failed" in result.detail
    assert "run `git merge --abort` by hand" in result.detail
    monkeypatch.setattr(changelog_sync, "git_bounded", real)
    git_in(straddle.clone, "merge", "--abort")


@pytest.mark.parametrize("state_unreadable", [False, True])
def test_a_long_hook_report_does_not_cut_the_abort_notes(
    straddle: ReleaseMovedRepo,
    monkeypatch: pytest.MonkeyPatch,
    state_unreadable: bool,
) -> None:
    real = changelog_sync.git_bounded
    probes: list[list[str]] = []
    report = "".join(f"  violation row {i}: {'z' * 90}\n" for i in range(12))

    def _fake(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[-1] == "MERGE_HEAD":
            probes.append(argv)
            if state_unreadable and len(probes) > 2:
                msg = "git rev-parse timed out after 10s"
                raise GitFailedError(msg)
        if argv[:2] == ["merge", "--abort"]:
            return subprocess.CompletedProcess(argv, 1, "", report)
        return real(worktree, argv, timeout)

    def _commit_fails(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
        if argv[0] == "commit":
            return subprocess.CompletedProcess(argv, 1, "", report)
        return None

    _hooked_fake(monkeypatch, _commit_fails)
    monkeypatch.setattr(changelog_sync, "git_bounded", _fake)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert len(result.detail) <= changelog_sync.DETAIL_LIMIT
    # Posted text is capped per line (120 chars) and the sync's own cap still
    # applies, so the warning has to be a short line ahead of the hook report.
    posted = redact_and_cap(result.detail)
    assert posted.splitlines()[0] == (
        "the worktree is mid-merge, run `git merge --abort` by hand"
    )
    assert "git merge --abort failed (git merge exited 1:" in posted
    assert ("could not determine merge state" in posted) is state_unreadable
    assert "git commit exited 1:   violation row 0:" in posted
    monkeypatch.setattr(changelog_sync, "git_bounded", real)
    git_in(straddle.clone, "merge", "--abort")


def test_a_merge_failure_that_leaves_no_merge_head_skips_the_abort(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.git_bounded
    calls: list[list[str]] = []

    def _record(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return real(worktree, argv, timeout)

    def _refuse_merge(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
        if argv[0] == "merge":
            return subprocess.CompletedProcess(argv, 1, "", "merge refused\n")
        return None

    _hooked_fake(monkeypatch, _refuse_merge)
    monkeypatch.setattr(changelog_sync, "git_bounded", _record)
    before = _state(straddle.clone)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "git merge exited 1: merge refused" in result.detail
    assert ["merge", "--abort"] not in calls
    assert "abort" not in result.detail
    assert _state(straddle.clone) == before


def test_an_in_progress_merge_is_refused(straddle: ReleaseMovedRepo) -> None:
    clone = straddle.clone
    git_in(clone, "merge", "--no-ff", "--no-commit", "origin/main")
    assert _merge_head(clone)
    before = _state(clone)

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert result.disposition is None
    assert "in-progress merge" in result.detail
    assert _state(clone) == before
    git_in(clone, "merge", "--abort")


def test_a_merge_tree_error_is_unavailable(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unavailable(*_a: object, **_k: object) -> MergeTreeResult:
        return MergeTreeResult("unavailable", None, (), "too old")

    monkeypatch.setattr(changelog_sync, "merge_tree", _unavailable)

    result = sync_changelog(straddle.clone, "main")

    assert (result.state, result.detail) == ("unavailable", "too old")


def test_a_blob_read_timeout_is_unavailable(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _timeout(*_a: object, **_k: object) -> subprocess.CompletedProcess[bytes]:
        cmd = "git show"
        raise subprocess.TimeoutExpired(cmd, 10.0)

    monkeypatch.setattr(changelog_sync, "run_git", _timeout)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "timed out" in result.detail


def test_an_ancestry_error_is_unavailable(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.git_bounded

    def _broken_merge_base(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[0] == "merge-base":
            return subprocess.CompletedProcess(argv, 128, "", "fatal: bad\n")
        return real(worktree, argv, timeout)

    monkeypatch.setattr(changelog_sync, "git_bounded", _broken_merge_base)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "git merge-base exited 128" in result.detail


# --- line endings ------------------------------------------------------------------


def test_crlf_changelog_is_preserved_byte_for_byte(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = cut_straddle_repo(tmp_path, make_git_repo, changelog_eol="\r\n")

    result = sync_changelog(scenario.clone, "main")

    assert result.state == "moved"
    committed = _committed_changelog(scenario.clone)
    assert committed == CL_EXPECTED.replace("\n", "\r\n").encode("utf-8")
    assert b"\n" not in committed.replace(b"\r\n", b"")


# --- the helper move (#3190 R7) ----------------------------------------------------


def _moved_names_taken_from_the_repair_helpers(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "tests._changelog_repair_helpers"
        ):
            found.extend(alias.name for alias in node.names if alias.name in _MOVED)
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_changelog_repair_helpers"
            and node.attr in _MOVED
        ):
            found.append(node.attr)
    return found


def test_moved_builders_are_imported_from_the_cut_helpers_only() -> None:
    offenders = {
        path.name: names
        for path in sorted(_TESTS.glob("*.py"))
        if path.name != "_changelog_repair_helpers.py"
        and (names := _moved_names_taken_from_the_repair_helpers(path))
    }

    assert offenders == {}
    for name in _MOVED:
        assert hasattr(_changelog_cut_helpers, name), name
    assert CL_BASE.startswith("# Changelog")


def _git_bounded_failing(
    monkeypatch: pytest.MonkeyPatch, fails: Callable[[list[str]], bool]
) -> None:
    """Make ``changelog_sync.git_bounded`` exit 128 for argv *fails* matches."""
    real = changelog_sync.git_bounded

    def _fake(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if fails(argv):
            return subprocess.CompletedProcess(argv, 128, "", "fatal: injected\n")
        return real(worktree, argv, timeout)

    monkeypatch.setattr(changelog_sync, "git_bounded", _fake)


def test_an_unreadable_head_is_unavailable(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_bounded_failing(
        monkeypatch, lambda argv: argv == ["rev-parse", "--verify", "HEAD"]
    )

    result = sync_changelog(straddle.clone, "main")

    assert (result.state, result.head_sha) == ("unavailable", None)
    assert result.base_sha == straddle.main_sha
    assert result.detail == "HEAD does not resolve"


def test_a_failed_status_is_unavailable(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_bounded_failing(monkeypatch, lambda argv: argv[0] == "status")
    before = _state(straddle.clone)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "git status exited 128" in result.detail
    assert _state(straddle.clone) == before


def test_a_blob_read_oserror_is_unavailable(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _oserror(*_a: object, **_k: object) -> subprocess.CompletedProcess[bytes]:
        msg = "no git"
        raise OSError(msg)

    monkeypatch.setattr(changelog_sync, "run_git", _oserror)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "could not run: no git" in result.detail


def test_an_unreadable_merge_state_still_aborts(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.git_bounded

    def _fake(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[-1] == "MERGE_HEAD" and _merge_head(worktree):
            msg = "git rev-parse timed out after 10s"
            raise GitFailedError(msg)
        return real(worktree, argv, timeout)

    _hooked_fake(monkeypatch, _hook_says_no)
    monkeypatch.setattr(changelog_sync, "git_bounded", _fake)
    before = _state(straddle.clone)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert not _merge_head(straddle.clone)
    assert _state(straddle.clone) == before


def test_merge_and_commit_are_unbounded_while_probes_stay_bounded(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.git_bounded
    bounded: list[list[str]] = []

    def _record(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        bounded.append(argv)
        return real(worktree, argv, timeout)

    unbounded = _hooked_fake(monkeypatch, lambda _argv: None)
    monkeypatch.setattr(changelog_sync, "git_bounded", _record)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "moved"
    assert [argv[0] for argv in unbounded] == ["merge", "commit"]
    assert ["add", "--", "CHANGELOG.md"] in bounded
    assert not [argv for argv in bounded if argv[0] in {"merge", "commit"}]


def test_a_hook_backgrounding_a_helper_on_stdout_does_not_hang_the_sync(
    straddle: ReleaseMovedRepo, tmp_path: Path
) -> None:
    pid_file = tmp_path / "hook-helper.pid"
    hooks = straddle.clone / _git_sandbox.git(
        straddle.clone, "rev-parse", "--git-path", "hooks"
    )
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-commit"
    script = f"#!/bin/sh\nsleep {_HOOK_HELPER_SECONDS} &\necho $! > {pid_file}\n"
    hook.write_text(script + "exit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    started = time.monotonic()
    try:
        result = sync_changelog(straddle.clone, "main")
        elapsed = time.monotonic() - started
    finally:
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError, ValueError):
                os.kill(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)

    assert pid_file.exists(), "the pre-commit hook did not run"
    assert result.state == "moved"
    assert elapsed < _HOOK_HELPER_SECONDS / 2


def test_an_interrupted_commit_aborts_the_merge_and_reraises(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _interrupt(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
        if argv[0] == "commit":
            raise KeyboardInterrupt
        return None

    _hooked_fake(monkeypatch, _interrupt)
    before = _state(straddle.clone)

    with pytest.raises(KeyboardInterrupt):
        sync_changelog(straddle.clone, "main")

    assert not _merge_head(straddle.clone)
    assert _state(straddle.clone) == before


class TestUnionConflict:
    """``--union-conflict`` (#3861): one plain merge for a sibling-bullet DIRTY PR."""

    def test_flag_off_leaves_sibling_scenario_clean(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        before = _state(clone)
        result = sync_changelog(clone, "epic/1", default_branch="main")
        assert result.state == "clean"
        assert _state(clone) == before

    def test_union_merge_is_plain_and_clears_github_dirty(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        branch_sha = _git_sandbox.git(clone, "rev-parse", "HEAD")
        assert probe_default_merge(clone, "epic/1").state == "clean"
        assert _changelog_cut_helpers.github_would_conflict(
            clone, "HEAD", "origin/epic/1"
        )

        result = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )

        assert result.state == "moved"
        assert result.inserted == ()
        epic_sha = _git_sandbox.git(clone, "rev-parse", "origin/epic/1")
        parents = _git_sandbox.git(clone, "rev-list", "--parents", "-n", "1", "HEAD")
        assert parents.split()[1:] == [branch_sha, epic_sha]
        changelog = _git_sandbox.git(clone, "show", "HEAD:CHANGELOG.md")
        assert _changelog_cut_helpers.GAMMA in changelog
        assert _changelog_cut_helpers.DELTA in changelog
        epic_changelog = _git_sandbox.git(clone, "show", "origin/epic/1:CHANGELOG.md")
        released = "## [1.0.0]"
        assert (
            changelog[changelog.index(released) :]
            == (epic_changelog[epic_changelog.index(released) :])
        )
        assert _git_sandbox.git(clone, "log", "-1", "--format=%s") == (
            changelog_sync.UNION_COMMIT_MESSAGE
        )
        assert _git_sandbox.git(clone, "status", "--porcelain") == ""
        assert not _merge_head(clone)
        assert not _changelog_cut_helpers.github_would_conflict(
            clone, "HEAD", "origin/epic/1"
        )

    def test_release_cut_with_flag_still_takes_the_rebuild_path(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        scenario = cut_straddle_repo(tmp_path, make_git_repo)
        clone = scenario.clone

        result = sync_changelog(
            clone, "main", union_conflict=True, default_branch="trunk"
        )

        assert result.state == "moved"
        assert result.inserted == (GAMMA,)
        assert _git_sandbox.git(clone, "log", "-1", "--format=%B").strip() == (
            changelog_sync.COMMIT_MESSAGE.strip()
        )
        text = _committed_changelog(clone).decode("utf-8")
        assert text == CL_EXPECTED
        origin_text = _git_sandbox.git(clone, "show", "origin/main:CHANGELOG.md")
        assert _released_part(text).rstrip() == _released_part(origin_text).rstrip()

    def test_second_run_after_moved_is_clean(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        first = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )
        second = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )
        assert first.state == "moved"
        assert second.state == "clean"

    def test_default_base_is_refused_and_writes_nothing(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        before = _state(clone)
        result = sync_changelog(
            clone, "main", union_conflict=True, default_branch="main"
        )
        assert result.state == "refused"
        assert result.disposition == changelog_sync.DISPOSITION_DEFAULT_BASE
        assert _state(clone) == before

    def test_default_read_from_origin_head_when_not_passed(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        result = sync_changelog(clone, "main", union_conflict=True)
        assert result.state == "refused"
        assert result.disposition == changelog_sync.DISPOSITION_DEFAULT_BASE

    def test_unavailable_when_origin_head_unset_and_no_default_passed(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        _git_sandbox.git(clone, "remote", "set-head", "origin", "-d")
        result = sync_changelog(clone, "epic/1", union_conflict=True)
        assert result.state == "unavailable"
        assert "origin/HEAD" in result.detail

    def test_explicit_default_bypasses_origin_head_read(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        _git_sandbox.git(clone, "remote", "set-head", "origin", "-d")
        result = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )
        assert result.state == "moved"

    def test_non_changelog_conflict_is_a_conflict(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        _git_sandbox.git(clone, "checkout", "epic/1")
        _changelog_cut_helpers.commit_files(
            clone, {"src/app.py": "def app():\n    return 3\n"}, "feat: epic app"
        )
        _git_sandbox.git(clone, "push", "origin", "epic/1")
        _git_sandbox.git(clone, "checkout", "dev/GEN-1")
        before = _state(clone)
        result = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )
        assert result.state == "conflict"
        assert "src/app.py" in result.conflicted_files
        assert _state(clone) == before
        assert not _merge_head(clone)

    def test_base_already_an_ancestor_of_head_is_clean(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        result = sync_changelog(
            clone, "main", union_conflict=True, default_branch="trunk"
        )
        assert result.state == "clean"

    def test_branch_without_changelog_change_is_clean_and_writes_nothing(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        """Epic child that skipped CHANGELOG.md while a sibling edited it.

        The base is not an ancestor of HEAD, and the base's CHANGELOG differs
        from the merge-base's, but the branch's equals it: nothing to union, so
        no needless merge commit.
        """
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        _git_sandbox.git(clone, "checkout", "-q", "-b", "dev/GEN-2", "main")
        commit_files(
            clone, {"src/app.py": "def app():\n    return 4\n"}, "feat: no changelog"
        )
        before = _state(clone)

        result = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )

        assert result.state == "clean"
        assert _state(clone) == before
        assert not _merge_head(clone)

    def test_base_moved_without_changelog_change_is_clean_and_writes_nothing(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        _changelog_cut_helpers.push_base_moved_without_changelog(clone, "epic/2")
        before = _state(clone)

        result = sync_changelog(
            clone, "epic/2", union_conflict=True, default_branch="main"
        )

        assert result.state == "clean"
        assert _state(clone) == before
        assert not _merge_head(clone)

    def test_dirty_tree_is_refused(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        (clone / "src" / "app.py").write_text("dirty\n", encoding="utf-8")
        result = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )
        assert result.state == "refused"
        assert result.disposition == DISPOSITION_DIRTY_WORKTREE

    def test_in_progress_merge_is_refused(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
        head = _git_sandbox.git(clone, "rev-parse", "HEAD")
        (clone / ".git" / "MERGE_HEAD").write_text(head + "\n", encoding="utf-8")
        result = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )
        assert result.state == "refused"
        assert "in-progress merge" in result.detail

    def test_failed_union_merge_aborts(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)

        def _fail_union_merge(
            argv: list[str],
        ) -> subprocess.CompletedProcess[str] | None:
            if argv[:2] == ["merge", "--no-ff"] and "-m" in argv:
                return subprocess.CompletedProcess(
                    argv, 1, "", "simulated merge failure\n"
                )
            return None

        _hooked_fake(monkeypatch, _fail_union_merge)
        before = _state(clone)
        result = sync_changelog(
            clone, "epic/1", union_conflict=True, default_branch="main"
        )
        assert result.state == "unavailable"
        assert "simulated merge failure" in result.detail
        assert _state(clone) == before
        assert not _merge_head(clone)


# --- two releases since the fork, real pre-commit hook (#4070) ----------------


def test_two_releases_since_the_fork_move_with_the_freeze_hook_installed(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    install_pre_commit_hook(clone, _freeze_hook())

    result = sync_changelog(clone, "main")

    assert (result.state, result.disposition) == ("moved", None)
    parents = git_in(clone, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1:] == [scenario.branch_sha, scenario.main_sha]
    text = _committed_changelog(clone).decode("utf-8")
    assert text == CL_EXPECTED_TWO
    assert _released_part_from(text, "1.2.0") == _released_part_from(
        CL_MAIN_TWO, "1.2.0"
    )
    assert git_in(clone, "status", "--porcelain") == ""
    assert not _merge_head(clone)


def test_a_failing_hook_puts_its_own_lines_in_the_detail(
    straddle: ReleaseMovedRepo,
) -> None:
    install_pre_commit_hook(straddle.clone, "#!/bin/sh\n" + _FAILING_HOOK_BODY)
    before = _state(straddle.clone)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert result.detail.startswith("git commit exited 1: ")
    assert "  [entry_outside_unreleased] v1.2.0: x" in result.detail
    assert "  [entry_outside_unreleased] v1.1.0: y" in result.detail
    assert "[INFO]" not in result.detail
    assert len(result.detail) <= changelog_sync.DETAIL_LIMIT
    assert not _merge_head(straddle.clone)
    assert _state(straddle.clone) == before


def _printing_hook(output: str) -> str:
    """A pre-commit hook that prints *output* and fails."""
    return f"#!/bin/sh\ncat <<'EOF'\n{output}\nEOF\nexit 1\n"


def test_a_token_straddling_the_cap_is_redacted_whole(
    straddle: ReleaseMovedRepo,
) -> None:
    token = "ghp_" + "a1" * 18
    # Starts the token 20 characters short of the cap, so a cut made before the
    # redaction would leave a prefix that no longer matches the token pattern.
    padding = "p" * (changelog_sync.DETAIL_LIMIT - 20 - len("git commit exited 1: \n"))
    install_pre_commit_hook(straddle.clone, _printing_hook(f"{padding}\n{token}"))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "ghp_" not in result.detail
    assert result.detail.endswith("<redacted>")


def test_secret_lines_in_hook_output_are_withheld(
    straddle: ReleaseMovedRepo,
) -> None:
    short_password = "hunter2" + "abc"
    key_id = "AKIA" + "ABCDEFGH12345678"
    row = "  [entry_outside_unreleased] v1.2.0: x"
    install_pre_commit_hook(
        straddle.clone,
        _printing_hook(f'password = "{short_password}"\nkey {key_id}\n{row}'),
    )

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert short_password not in result.detail
    assert key_id not in result.detail
    assert row in result.detail


def test_a_secret_scanners_output_is_withheld(
    straddle: ReleaseMovedRepo,
) -> None:
    # A Slack token shape that redact() does not match, built at runtime.
    token = "-".join(["xoxb", "1234567890", "1234567890", "a1b2c3d4e5f6"])
    report = f"- hook id: gitleaks\n- exit code: 1\n\nFinding: {token}"
    install_pre_commit_hook(straddle.clone, _printing_hook(report))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert token not in result.detail
    assert result.detail.startswith("git commit exited 1: ")
    assert "output withheld" in result.detail
    assert "- hook id: gitleaks\n- exit code: 1" in result.detail


def test_a_passing_scanner_does_not_withhold_another_hooks_lines(
    straddle: ReleaseMovedRepo,
) -> None:
    row = "  [entry_outside_unreleased] v1.2.0: x"
    report = (
        "gitleaks.................................................................Passed\n"
        "changelog-frozen.........................................................Failed\n"
        f"- hook id: changelog-frozen\n- exit code: 1\n{row}"
    )
    install_pre_commit_hook(straddle.clone, _printing_hook(report))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert row in result.detail
    assert "output withheld" not in result.detail


_ROW = "  [entry_outside_unreleased] v1.2.0: x"
_PASS_GITLEAKS = "gitleaks" + "." * 49 + "Passed"
_FAIL_GITLEAKS = "gitleaks" + "." * 49 + "Failed"
_FAIL_FROZEN = "changelog-frozen" + "." * 41 + "Failed"
_FROZEN_BLOCK = f"{_FAIL_FROZEN}\n- hook id: changelog-frozen\n- exit code: 1\n{_ROW}"


def _slack_token() -> str:
    return "-".join(["xoxb", "1234567890", "1234567890", "a1b2c3d4e5f6"])


def _fine_grained_token() -> str:
    return "github_pat_" + "A1b2C3d4E5" * 3


def _oauth_token() -> str:
    return "gho_" + "a1B2" * 9


_TOKENS = pytest.mark.parametrize(
    "make_token", [_slack_token, _fine_grained_token, _oauth_token]
)


@_TOKENS
def test_a_vendor_token_echoed_by_an_ordinary_hook_is_redacted(
    straddle: ReleaseMovedRepo, make_token: Callable[[], str]
) -> None:
    token = make_token()
    report = f"{_FAIL_FROZEN}\n- hook id: ruff\n- exit code: 1\nE501 line: {token}"
    install_pre_commit_hook(straddle.clone, _printing_hook(report))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert token not in result.detail
    assert "<redacted>" in result.detail


def test_a_fine_grained_token_straddling_the_cap_is_redacted_whole(
    straddle: ReleaseMovedRepo,
) -> None:
    token = _fine_grained_token()
    padding = "p" * (changelog_sync.DETAIL_LIMIT - 20 - len("git commit exited 1: \n"))
    install_pre_commit_hook(straddle.clone, _printing_hook(f"{padding}\n{token}"))

    result = sync_changelog(straddle.clone, "main")

    assert "github_pat" not in result.detail
    assert result.detail.endswith("<redacted>")


@pytest.mark.parametrize("scanner_first", [True, False])
def test_a_failing_scanner_does_not_hide_the_freeze_hooks_rows(
    straddle: ReleaseMovedRepo, scanner_first: bool
) -> None:
    token = _slack_token()
    scanner = (
        f"{_FAIL_GITLEAKS}\n- hook id: gitleaks\n- exit code: 1\n\n"
        f"Finding: RuleID slack\nSecret: {token}"
    )
    blocks = [scanner, _FROZEN_BLOCK] if scanner_first else [_FROZEN_BLOCK, scanner]
    install_pre_commit_hook(straddle.clone, _printing_hook("\n".join(blocks)))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert _ROW in result.detail
    assert token not in result.detail
    assert "Finding" not in result.detail
    assert "- hook id: gitleaks\n- exit code: 1" in result.detail
    assert "- hook id: changelog-frozen" in result.detail
    assert "output withheld" in result.detail


def test_a_status_shaped_line_inside_a_scanner_block_does_not_end_its_withholding(
    straddle: ReleaseMovedRepo,
) -> None:
    token = _slack_token()
    scanner = (
        f"{_FAIL_GITLEAKS}\n- hook id: gitleaks\n- exit code: 1\n\n"
        f"Finding: diagnostic{'.' * 30}Failed\nSecret: {token}"
    )
    install_pre_commit_hook(
        straddle.clone, _printing_hook(f"{scanner}\n{_FROZEN_BLOCK}")
    )

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert token not in result.detail
    assert "Secret:" not in result.detail
    assert "- hook id: gitleaks\n- exit code: 1" in result.detail
    assert _ROW in result.detail  # the genuine failing hook after it survives


def test_a_status_shaped_line_without_metadata_stays_in_its_block() -> None:
    scanner = [_FAIL_GITLEAKS, "- hook id: gitleaks", "x....Failed", "value"]
    frozen = [_FAIL_FROZEN, "- hook id: changelog-frozen"]

    assert changelog_sync._failing_blocks([*scanner, *frozen]) == [scanner, frozen]


def test_a_diagnostic_naming_a_scanner_file_is_not_a_scanner_report(
    straddle: ReleaseMovedRepo,
) -> None:
    ruff = (
        "ruff" + "." * 55 + "Failed\n- hook id: ruff\n- exit code: 1\n"
        "tests/test_gitleaks.py:3:1: F401 unused import"
    )
    install_pre_commit_hook(straddle.clone, _printing_hook(f"{ruff}\n{_FROZEN_BLOCK}"))

    result = sync_changelog(straddle.clone, "main")

    assert _ROW in result.detail
    assert "F401 unused import" in result.detail
    assert "output withheld" not in result.detail


def test_a_scanner_identified_by_hook_id_alone_is_withheld(
    straddle: ReleaseMovedRepo,
) -> None:
    token = _slack_token()
    scanner = (
        "Scan staged files" + "." * 40 + "Failed\n- hook id: detect-secrets\n"
        f"- exit code: 1\nFinding: {token}"
    )
    install_pre_commit_hook(straddle.clone, _printing_hook(scanner))

    result = sync_changelog(straddle.clone, "main")

    assert token not in result.detail
    assert "output withheld" in result.detail


def test_a_diagnostic_after_a_passing_hook_reaches_the_detail(
    straddle: ReleaseMovedRepo,
) -> None:
    report = f"ruff{'.' * 55}Passed\ncommit-msg: subject must start with a type"
    install_pre_commit_hook(straddle.clone, _printing_hook(report))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "commit-msg: subject must start with a type" in result.detail
    assert "no output" not in result.detail


@pytest.mark.parametrize(
    ("text", "leftover"),
    [
        ("Authorization: Basic ZHVtbXk=", "ZHVtbXk="),
        ("sk-" + "a" * 10 + "-" + "b" * 12, "b" * 12),
    ],
)
def test_scrub_output_leaves_no_credential_suffix(text: str, leftover: str) -> None:
    scrubbed = changelog_sync._scrub_output(f"row\n{text}")

    assert leftover not in scrubbed
    assert scrubbed.startswith("row\n")


_KEY_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"
_NEXT_LINE_VALUE = "zx81Qm4Lp9RtVw2Yb7Nc"
#: A multiline secret whose marker or key sits on a different line from the value
#: (output text, the value that must not survive).
_MULTILINE_SECRETS = pytest.mark.parametrize(
    ("text", "leftover"),
    [
        (
            f'private_key = "-----BEGIN PRIVATE KEY-----\n{_KEY_BODY}\n'
            '-----END PRIVATE KEY-----"',
            _KEY_BODY,
        ),
        (f"auth_token =\n{_NEXT_LINE_VALUE}", _NEXT_LINE_VALUE),
        (f"api_key:\n  {_NEXT_LINE_VALUE}", _NEXT_LINE_VALUE),
    ],
    ids=["pem-assignment", "token-next-line", "key-indented-next-line"],
)


@_MULTILINE_SECRETS
def test_scrub_output_redacts_a_multiline_secret_whole(
    text: str, leftover: str
) -> None:
    scrubbed = changelog_sync._scrub_output(f"row\n{text}")

    assert leftover not in scrubbed
    assert scrubbed.startswith("row\n")


@_MULTILINE_SECRETS
def test_a_multiline_secret_in_hook_output_reaches_neither_output_path(
    straddle: ReleaseMovedRepo, text: str, leftover: str
) -> None:
    report = f"{_FAIL_FROZEN}\n- hook id: ruff\n- exit code: 1\n{text}"
    install_pre_commit_hook(straddle.clone, _printing_hook(report))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    # The CLI posts ``redact(detail)``; the finalize note posts ``redact_and_cap``.
    assert leftover not in redact(result.detail)
    assert leftover not in redact_and_cap(result.detail)
    assert leftover not in result.detail


@pytest.mark.parametrize("colour", [False, True])
def test_a_verbose_passing_scanner_does_not_withhold_the_freeze_rows(
    straddle: ReleaseMovedRepo, colour: bool
) -> None:
    passed = _PASS_GITLEAKS
    failed = _FAIL_FROZEN
    if colour:
        passed = passed.replace("Passed", "\x1b[42mPassed\x1b[m")
        failed = failed.replace("Failed", "\x1b[41mFailed\x1b[m")
    report = (
        f"{passed}\n- hook id: gitleaks\n- duration: 0.05s\n"
        f"{failed}\n- hook id: changelog-frozen\n- exit code: 1\n{_ROW}"
    )
    install_pre_commit_hook(straddle.clone, _printing_hook(report))

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert _ROW in result.detail
    assert "output withheld" not in result.detail
    assert "gitleaks" not in result.detail
    assert "\x1b" not in result.detail


def test_a_failed_merge_carries_its_stdout_lines(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _failing_merge(argv: list[str]) -> subprocess.CompletedProcess[str] | None:
        if argv[0] == "merge":
            return subprocess.CompletedProcess(
                argv,
                1,
                "Auto-merging CHANGELOG.md\nCONFLICT (content): x\n",
                "Automatic merge failed\n",
            )
        return None

    _hooked_fake(monkeypatch, _failing_merge)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "CONFLICT (content): x" in result.detail
    assert not _merge_head(straddle.clone)


def test_other_commands_keep_the_first_stderr_line_detail(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync.git_bounded

    def _failing_status(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[0] == "status":
            return subprocess.CompletedProcess(argv, 1, "", "first\nsecond\n")
        return real(worktree, argv, timeout)

    monkeypatch.setattr(changelog_sync, "git_bounded", _failing_status)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "git status exited 1: first" in result.detail
    assert "second" not in result.detail


# --- release tags that exist on origin only (#4070) ----------------------------


def _drop_new_release_tags(clone: Path) -> None:
    """Leave ``v1.1.0`` and ``v1.2.0`` on origin only, as after a release run."""
    git_in(clone, "tag", "-d", "v1.1.0", "v1.2.0")


def _local_tags(clone: Path) -> list[str]:
    return git_in(clone, "tag", "--list").split()


def test_release_tags_on_origin_only_are_fetched_before_the_merge(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    _drop_new_release_tags(clone)
    # Origin's main moves past the tracking ref: a tag fetch must not follow it.
    git_in(clone, "checkout", "-q", "-b", "ahead", "origin/main")
    ahead_sha = commit_files(clone, {"src/other.py": "OTHER = 3\n"}, "main moves")
    git_in(clone, "push", "-q", "origin", "ahead:main")
    git_in(clone, "update-ref", "refs/remotes/origin/main", scenario.main_sha)
    git_in(clone, "checkout", "-q", _changelog_cut_helpers.BRANCH)
    install_pre_commit_hook(clone, _freeze_hook())

    result = sync_changelog(clone, "main")

    assert (result.state, result.detail) == ("moved", "")
    assert git_in(clone, "rev-parse", "origin/main") == scenario.main_sha
    assert ahead_sha != scenario.main_sha
    assert _local_tags(clone) == ["v1.0.0", "v1.1.0", "v1.2.0"]
    assert _committed_changelog(clone).decode("utf-8") == CL_EXPECTED_TWO


def test_a_failed_tag_fetch_does_not_fail_a_sync_that_can_succeed(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    git_in(clone, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    install_pre_commit_hook(clone, _freeze_hook())

    result = sync_changelog(clone, "main")

    assert (result.state, result.detail) == ("moved", "")


def test_a_failed_tag_fetch_is_noted_when_the_commit_then_fails(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    _drop_new_release_tags(clone)
    git_in(clone, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    install_pre_commit_hook(clone, _freeze_hook())
    before = _state(clone)

    result = sync_changelog(clone, "main")

    assert result.state == "unavailable"
    first = result.detail.splitlines()[0]
    assert first.startswith("release tag fetch failed (git fetch exited 128: ")
    assert "more than one untagged version heading (2)" in result.detail
    assert _state(clone) == before
    assert not _merge_head(clone)


def test_a_failed_tag_fetch_note_is_one_redacted_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stderr = (
        "fatal: unable to access 'https://bob:hunter2abc@example.com/x.git/'\n"
        "remote: second diagnostic line\n"
    )

    def _failing_fetch(
        _worktree: Path, argv: list[str], _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 128, "", stderr)

    monkeypatch.setattr(changelog_sync, "git_bounded", _failing_fetch)

    (note,) = changelog_sync._fetch_release_tags(tmp_path)

    assert note.startswith("release tag fetch failed (git fetch exited 128: fatal:")
    assert "hunter2abc" not in note
    assert "second diagnostic" not in note


def test_a_credential_straddling_the_note_cap_leaves_no_fragment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prefix = "fatal: unable to access '"
    head = "git fetch exited 128: "
    # Pad so the 200-character cut falls inside the password, after "Hunter2a".
    url_head = "https://bob:"
    padding = "a" * (
        changelog_sync._NOTE_REASON_LIMIT - len(head + prefix + url_head) - 8
    )
    url = f"{url_head}Hunter2abcdefgh@example.com/x.git/"
    stderr = f"{prefix}{padding}{url}'\nremote: second\n"

    def _failing_fetch(
        _worktree: Path, argv: list[str], _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 128, "", stderr)

    monkeypatch.setattr(changelog_sync, "git_bounded", _failing_fetch)

    (note,) = changelog_sync._fetch_release_tags(tmp_path)

    assert "\n" not in note
    assert "Hunter2" not in note
    assert "second" not in note


def test_the_union_merge_fetches_release_tags_and_a_clean_answer_does_not(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    clone = _changelog_cut_helpers.epic_sibling_repo(tmp_path, make_git_repo)
    git_in(clone, "tag", "v1.0.0", "main")
    git_in(clone, "push", "-q", "origin", "v1.0.0")
    git_in(clone, "tag", "-d", "v1.0.0")

    clean = sync_changelog(clone, "epic/1", default_branch="main")

    assert clean.state == "clean"
    assert _local_tags(clone) == []

    moved = sync_changelog(clone, "epic/1", union_conflict=True, default_branch="main")

    assert moved.state == "moved"
    assert _local_tags(clone) == ["v1.0.0"]


def test_an_unrelated_remote_tag_is_not_fetched(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    # A tag named like a remote-tracking branch would shadow it by short name.
    shadow = f"origin/{_changelog_cut_helpers.BRANCH}"
    git_in(clone, "tag", shadow, "HEAD")
    git_in(clone, "push", "-q", "origin", f"refs/tags/{shadow}")
    git_in(clone, "tag", "-d", shadow)
    _drop_new_release_tags(clone)
    install_pre_commit_hook(clone, _freeze_hook())

    result = sync_changelog(clone, "main")

    assert (result.state, result.detail) == ("moved", "")
    assert _local_tags(clone) == ["v1.0.0", "v1.1.0", "v1.2.0"]


@pytest.mark.parametrize(
    "mapping",
    [
        "+refs/tags/v1.1.0:refs/heads/victim",
        "+refs/tags/v*:refs/remotes/origin/tag-v*",
    ],
    ids=["tag-to-local-branch", "tag-to-tracking-ref"],
)
def test_a_configured_fetch_mapping_does_not_move_a_ref_during_the_tag_fetch(
    tmp_path: Path, make_git_repo: Callable[..., Path], mapping: str
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    git_in(clone, "branch", "victim", "v1.0.0")
    git_in(clone, "config", "--add", "remote.origin.fetch", mapping)
    _drop_new_release_tags(clone)
    install_pre_commit_hook(clone, _freeze_hook())

    result = sync_changelog(clone, "main")

    assert (result.state, result.detail) == ("moved", "")
    assert _local_tags(clone) == ["v1.0.0", "v1.1.0", "v1.2.0"]  # the fetch ran
    assert git_in(clone, "rev-parse", "victim") == git_in(clone, "rev-parse", "v1.0.0")
    assert "refs/remotes/origin/tag-" not in _branch_tips(clone)


def _during_fetch(
    monkeypatch: pytest.MonkeyPatch, act: Callable[[], None]
) -> list[list[str]]:
    """Run *act* in place of the tag fetch; the abort attempts git sees."""
    attempts: list[list[str]] = []
    real = changelog_sync.git_bounded

    def _record(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["merge", "--abort"]:
            attempts.append(argv)
        return real(worktree, argv, timeout)

    def _fetch(_worktree: Path) -> list[str]:
        act()
        return []

    monkeypatch.setattr(changelog_sync, "git_bounded", _record)
    monkeypatch.setattr(changelog_sync, "_fetch_release_tags", _fetch)
    return attempts


def test_a_merge_started_during_the_fetch_is_neither_merged_into_nor_aborted(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = straddle.clone
    merges = _hooked_fake(monkeypatch, lambda _argv: None)
    attempts = _during_fetch(
        monkeypatch,
        lambda: git_in(clone, "merge", "--no-ff", "--no-commit", "origin/main"),
    )

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert "in-progress merge" in result.detail
    assert attempts == []
    assert [argv for argv in merges if argv[0] in {"merge", "commit"}] == []
    assert _merge_head(clone)  # the other process's merge is untouched
    git_in(clone, "merge", "--abort")


def test_a_head_that_moved_during_the_fetch_keeps_the_newer_commit(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = straddle.clone
    merges = _hooked_fake(monkeypatch, lambda _argv: None)
    newer: list[str] = []
    attempts = _during_fetch(
        monkeypatch,
        lambda: newer.append(commit_files(clone, {"src/newer.py": "N = 1\n"}, "newer")),
    )

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert "HEAD moved from" in result.detail
    assert newer[0] in result.detail
    assert result.head_sha == newer[0]
    assert attempts == []
    assert [argv for argv in merges if argv[0] in {"merge", "commit"}] == []
    assert git_in(clone, "rev-parse", "HEAD") == newer[0]
    assert (clone / "src" / "newer.py").is_file()
    assert not _merge_head(clone)


def _branch_tips(clone: Path) -> str:
    return git_in(clone, "for-each-ref", "--format=%(refname) %(objectname)")


@pytest.mark.parametrize(
    ("switch", "now"),
    [
        (("checkout", "-q", "-b", "other"), "refs/heads/other"),
        (("checkout", "-q", "--detach"), "a detached HEAD"),
    ],
    ids=["other-branch", "detached"],
)
def test_a_branch_switched_to_during_the_fetch_at_the_same_commit_is_refused(
    straddle: ReleaseMovedRepo,
    monkeypatch: pytest.MonkeyPatch,
    switch: tuple[str, ...],
    now: str,
) -> None:
    clone = straddle.clone
    merges = _hooked_fake(monkeypatch, lambda _argv: None)
    attempts = _during_fetch(monkeypatch, lambda: git_in(clone, *switch))
    start = git_in(clone, "rev-parse", "HEAD")
    branch = f"refs/heads/{_changelog_cut_helpers.BRANCH}"

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert f"the checked-out branch changed from {branch} to {now}" in result.detail
    assert attempts == []
    assert [argv for argv in merges if argv[0] in {"merge", "commit"}] == []
    assert git_in(clone, "rev-parse", "HEAD") == start
    assert f"{branch} {start}" in _branch_tips(clone)
    assert not _merge_head(clone)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (subprocess.CompletedProcess([], 0, "refs/heads/x\n", ""), "refs/heads/x"),
        (subprocess.CompletedProcess([], 1, "", ""), ""),
        (subprocess.CompletedProcess([], 128, "", "fatal"), None),
        (GitFailedError("git symbolic-ref timed out"), None),
    ],
    ids=["branch", "detached", "git-error", "unrunnable"],
)
def test_checked_out_ref_classifies_symbolic_ref(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answer: subprocess.CompletedProcess[str] | GitFailedError,
    expected: str | None,
) -> None:
    def _fake(
        _worktree: Path, _argv: list[str], _timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if isinstance(answer, GitFailedError):
            raise answer
        return answer

    monkeypatch.setattr(changelog_sync, "git_bounded", _fake)

    assert changelog_sync._checked_out_ref(tmp_path, 1.0) == expected


def _ref_probe_failing_on(
    monkeypatch: pytest.MonkeyPatch, failing: set[int]
) -> list[str]:
    """Make the n-th (1-based) ``_checked_out_ref`` call unreadable; log the fetches.

    Returns the list the fake tag fetch appends to, so a test can see whether the
    fetch ran.
    """
    real = changelog_sync._checked_out_ref
    calls: list[int] = []
    fetches: list[str] = []

    def _ref(worktree: Path, timeout: float) -> str | None:
        calls.append(1)
        return None if len(calls) in failing else real(worktree, timeout)

    def _fetch(_worktree: Path) -> list[str]:
        fetches.append("fetch")
        return []

    monkeypatch.setattr(changelog_sync, "_checked_out_ref", _ref)
    monkeypatch.setattr(changelog_sync, "_fetch_release_tags", _fetch)
    return fetches


def test_an_unreadable_branch_after_the_fetch_is_refused(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = straddle.clone
    merges = _hooked_fake(monkeypatch, lambda _argv: None)
    start = git_in(clone, "rev-parse", "HEAD")
    fetches = _ref_probe_failing_on(monkeypatch, {2})

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert "to an unreadable HEAD during the release tag fetch" in result.detail
    assert result.head_sha == start
    assert fetches == ["fetch"]
    assert [argv for argv in merges if argv[0] in {"merge", "commit"}] == []
    assert not _merge_head(clone)


@pytest.mark.parametrize("failing", [{1}, {1, 2}], ids=["before-only", "both"])
def test_an_unreadable_branch_before_the_fetch_is_refused_before_it(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch, failing: set[int]
) -> None:
    clone = straddle.clone
    merges = _hooked_fake(monkeypatch, lambda _argv: None)
    start = git_in(clone, "rev-parse", "HEAD")
    tips = _branch_tips(clone)
    fetches = _ref_probe_failing_on(monkeypatch, failing)

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert "could not be read before the release tag fetch" in result.detail
    assert result.head_sha == start
    assert fetches == []
    assert [argv for argv in merges if argv[0] in {"merge", "commit"}] == []
    assert _branch_tips(clone) == tips
    assert not _merge_head(clone)


def _saved_fetch_head(clone: Path) -> Path:
    """Plant a ``FETCH_HEAD`` a caller saved, as after ``git fetch origin <pr>``."""
    path = Path(git_in(clone, "rev-parse", "--absolute-git-dir")) / "FETCH_HEAD"
    path.write_text("deadbeef\t\tbranch 'pr' of saved\n", encoding="utf-8")
    return path


def test_a_saved_fetch_head_survives_a_successful_sync(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    _drop_new_release_tags(clone)
    install_pre_commit_hook(clone, _freeze_hook())
    saved = _saved_fetch_head(clone)
    content = saved.read_text(encoding="utf-8")

    result = sync_changelog(clone, "main")

    assert (result.state, result.detail) == ("moved", "")
    assert _local_tags(clone) == ["v1.0.0", "v1.1.0", "v1.2.0"]  # the fetch ran
    assert saved.read_text(encoding="utf-8") == content


def test_a_saved_fetch_head_survives_a_refused_sync(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario = two_release_straddle_repo(tmp_path, make_git_repo)
    clone = scenario.clone
    _drop_new_release_tags(clone)
    saved = _saved_fetch_head(clone)
    content = saved.read_text(encoding="utf-8")
    real = changelog_sync._fetch_release_tags

    def _fetch_then_move(worktree: Path) -> list[str]:
        notes = real(worktree)
        commit_files(clone, {"src/newer.py": "N = 1\n"}, "newer")
        return notes

    monkeypatch.setattr(changelog_sync, "_fetch_release_tags", _fetch_then_move)

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert _local_tags(clone) == ["v1.0.0", "v1.1.0", "v1.2.0"]  # the fetch ran
    assert saved.read_text(encoding="utf-8") == content


def test_the_fetch_notes_stay_in_a_post_fetch_refusal(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = straddle.clone

    def _fetch(_worktree: Path) -> list[str]:
        commit_files(clone, {"src/newer.py": "N = 1\n"}, "newer")
        return ["release tag fetch failed (offline)"]

    monkeypatch.setattr(changelog_sync, "_fetch_release_tags", _fetch)

    result = sync_changelog(clone, "main")

    assert result.state == "refused"
    assert result.detail.splitlines()[0] == "release tag fetch failed (offline)"


def test_an_unreadable_head_after_the_fetch_is_unavailable(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = changelog_sync._head_sha
    calls: list[int] = []

    def _head(worktree: Path, timeout: float) -> str | None:
        calls.append(1)
        return real(worktree, timeout) if len(calls) == 1 else None

    monkeypatch.setattr(changelog_sync, "_head_sha", _head)
    monkeypatch.setattr(changelog_sync, "_fetch_release_tags", lambda _w: [])

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "HEAD does not resolve after the release tag fetch" in result.detail
    assert result.head_sha is None
    assert not _merge_head(straddle.clone)
