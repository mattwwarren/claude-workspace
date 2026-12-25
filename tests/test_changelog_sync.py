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
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw import _git, changelog_sync, merge_probe
from cw.changelog_sync import DISPOSITION_DIRTY_WORKTREE, sync_changelog
from cw.merge_probe import GitFailedError, MergeTreeResult, probe_default_merge
from tests import _changelog_cut_helpers, _git_sandbox
from tests._changelog_cut_helpers import (
    CL_BASE,
    CL_BASE_EMPTY,
    CL_BRANCH,
    CL_BRANCH_FROM_EMPTY,
    CL_BRANCH_NO_SUBSECTION,
    CL_EXPECTED,
    CL_EXPECTED_CHANGED_ONLY,
    CL_EXPECTED_POPULATED,
    CL_MAIN,
    CL_MAIN_CHANGED_ONLY,
    CL_MAIN_POPULATED,
    GAMMA,
    RELEASED_1_0_0,
    ReleaseMovedRepo,
    commit_files,
    cut_straddle_repo,
    pyproject,
)
from tests._shared.git_repos import git_in, init_bare_origin
from tests._shared.source_scan import mentions_identifier

pytestmark = pytest.mark.release_cut

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_TESTS = Path(__file__).resolve().parent
_REAL_GATE = _TESTS.parent / ".claude" / "scripts" / "check_changelog_frozen.py"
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


# --- moved / created-subsection ----------------------------------------------


def _hooked_fake(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[list[str]], subprocess.CompletedProcess[str] | None],
) -> list[list[str]]:
    """Answer ``changelog_sync.run_git_unbounded`` calls with *respond* first.

    *respond* returns a result, raises, or returns ``None`` to run real git.
    The merge and the commit are the only calls routed here (#4269).
    """
    real = _git.run_git_unbounded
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
    # Both merge orders flag it; the version is named once.
    assert "released section(s) 1.1.0;" in result.detail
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
    real = _git.run_git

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


def test_a_failed_commit_redacts_a_token_straddling_the_merge_probe_cut(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``merge_probe.failure_detail`` seam: its 200-character cut applies first.

    This is not the ``_answer`` pin (``TestAnswerRedactsBeforeCut``): only the
    ``failure_detail`` fix turns it green, because the cut lands before ``_answer``.
    """
    token = "ghp_" + "a" * 36
    prefix = "git commit exited 1: "
    line = "x" * (merge_probe._DETAIL_LIMIT - len(prefix) - 20) + token

    def _failing_commit(
        argv: list[str],
    ) -> subprocess.CompletedProcess[str] | None:
        if argv[0] == "commit":
            return subprocess.CompletedProcess(argv, 1, "", line + "\n")
        return None

    _hooked_fake(monkeypatch, _failing_commit)

    result = sync_changelog(straddle.clone, "main")

    assert result.state == "unavailable"
    assert "git commit exited 1: " in result.detail
    assert "ghp_" not in result.detail
    assert "aaaa" not in result.detail
    assert "<redacted>" in result.detail


def test_a_failed_abort_is_named_in_the_detail(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = merge_probe.git_bounded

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
    real = merge_probe.git_bounded
    probes: list[list[str]] = []

    def _fake(
        worktree: Path, argv: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if argv[-1] == "MERGE_HEAD":
            probes.append(argv)
            if len(probes) > 1:
                msg = "git rev-parse timed out after 10s"
                raise GitFailedError(msg)
            return real(worktree, argv, timeout)
        if argv[:2] == ["merge", "--abort"]:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: no merge\n")
        return real(worktree, argv, timeout)

    _hooked_fake(monkeypatch, _hook_says_no)
    monkeypatch.setattr(changelog_sync, "git_bounded", _fake)

    result = sync_changelog(straddle.clone, "main")

    assert len(probes) == 2
    assert result.state == "unavailable"
    assert "could not determine merge state" in result.detail
    assert "git merge --abort failed" in result.detail
    assert "run `git merge --abort` by hand" in result.detail
    monkeypatch.setattr(changelog_sync, "git_bounded", real)
    git_in(straddle.clone, "merge", "--abort")


def test_a_merge_failure_that_leaves_no_merge_head_skips_the_abort(
    straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = merge_probe.git_bounded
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
    real = merge_probe.git_bounded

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
    source = path.read_text(encoding="utf-8")
    if not mentions_identifier(source, "_changelog_repair_helpers"):
        return []
    tree = ast.parse(source)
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
    real = merge_probe.git_bounded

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
    real = merge_probe.git_bounded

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
    real = merge_probe.git_bounded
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


def _freeze_check(repo: Path) -> int:
    """The real freeze script's exit code for merging HEAD into ``origin/main``."""
    return subprocess.run(
        [
            sys.executable,
            str(_REAL_GATE),
            "--changelog",
            str(repo / "CHANGELOG.md"),
            "--merge-into",
            "origin/main",
            "--json",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    ).returncode


def _empty_base_repo(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    *,
    branch_changelog: str = CL_BRANCH_FROM_EMPTY,
    main_changelog: str = CL_MAIN_CHANGED_ONLY,
) -> ReleaseMovedRepo:
    """A branch forked while ``[Unreleased]`` was empty (#4563)."""
    return cut_straddle_repo(
        tmp_path,
        make_git_repo,
        base_changelog=CL_BASE_EMPTY,
        branch_changelog=branch_changelog,
        main_changelog=main_changelog,
    )


class TestFreezeCheckMergeOrder:
    """#4563: the freeze check merges HEAD into the base, the reverse of a
    ``git merge`` in the worktree, and the union driver orders lines by side.
    """

    def test_a_branch_from_an_empty_unreleased_is_moved(
        self, tmp_path: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        clone = _empty_base_repo(tmp_path, make_git_repo).clone
        assert _freeze_check(clone) == 1

        result = sync_changelog(clone, "main")

        assert (result.state, result.disposition) == ("moved", None)
        assert result.inserted == (GAMMA,)
        committed = _committed_changelog(clone).decode("utf-8")
        assert committed == CL_EXPECTED_CHANGED_ONLY
        assert _freeze_check(clone) == 0
        assert sync_changelog(clone, "main").state == "clean"

    @pytest.mark.parametrize(
        ("changelogs", "check_exit", "state", "disposition"),
        [
            pytest.param(
                (CL_BASE_EMPTY, CL_BRANCH_FROM_EMPTY, CL_MAIN_CHANGED_ONLY),
                1,
                "moved",
                None,
                id="empty-base-changed-only",
            ),
            pytest.param(
                (CL_BASE_EMPTY, CL_BRANCH_FROM_EMPTY, CL_MAIN),
                1,
                "moved",
                None,
                id="empty-base-main",
            ),
            pytest.param(
                (CL_BASE_EMPTY, CL_BRANCH_FROM_EMPTY, CL_MAIN_POPULATED),
                1,
                "moved",
                None,
                id="empty-base-main-populated",
            ),
            pytest.param(
                (CL_BASE, CL_BRANCH, CL_MAIN),
                1,
                "moved",
                None,
                id="populated-base",
            ),
            pytest.param(
                (CL_BASE_EMPTY, CL_BRANCH_NO_SUBSECTION, CL_MAIN_CHANGED_ONLY),
                1,
                "refused",
                "changelog_ambiguous",
                id="no-subsection",
            ),
            pytest.param(
                (CL_BASE_EMPTY, CL_BASE_EMPTY, CL_MAIN_CHANGED_ONLY),
                0,
                "clean",
                None,
                id="no-changelog-change",
            ),
        ],
    )
    def test_a_failing_freeze_check_is_never_clean(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        changelogs: tuple[str, str, str],
        check_exit: int,
        state: str,
        disposition: str | None,
    ) -> None:
        base, branch, main = changelogs
        clone = cut_straddle_repo(
            tmp_path,
            make_git_repo,
            base_changelog=base,
            branch_changelog=branch,
            main_changelog=main,
        ).clone
        before_exit = _freeze_check(clone)

        result = sync_changelog(clone, "main")

        assert (before_exit, result.state, result.disposition) == (
            check_exit,
            state,
            disposition,
        )
        assert before_exit != 1 or result.state != "clean"
        assert result.state != "moved" or _freeze_check(clone) == 0

    def test_an_unavailable_freeze_order_probe_writes_nothing(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clone = _empty_base_repo(tmp_path, make_git_repo).clone
        real = merge_probe.merge_tree

        def _no_freeze_order(
            worktree: Path, ours: str, theirs: str, *, timeout: float
        ) -> MergeTreeResult:
            if ours != "HEAD":
                return MergeTreeResult("unavailable", None, (), "no freeze order")
            return real(worktree, ours, theirs, timeout=timeout)

        monkeypatch.setattr(changelog_sync, "merge_tree", _no_freeze_order)
        before = _state(clone)

        result = sync_changelog(clone, "main")

        assert (result.state, result.detail) == ("unavailable", "no freeze order")
        assert _state(clone) == before

    def test_both_merge_orders_are_probed(
        self, straddle: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = merge_probe.merge_tree
        orders: list[tuple[str, str]] = []

        def _spy(
            worktree: Path, ours: str, theirs: str, *, timeout: float
        ) -> MergeTreeResult:
            orders.append((ours, theirs))
            return real(worktree, ours, theirs, timeout=timeout)

        monkeypatch.setattr(changelog_sync, "merge_tree", _spy)

        sync_changelog(straddle.clone, "main")

        assert orders == [
            ("HEAD", straddle.main_sha),
            (straddle.main_sha, "HEAD"),
        ]

    @pytest.mark.parametrize(
        "branch_changelog",
        [
            pytest.param(CL_BRANCH_FROM_EMPTY, id="subsection"),
            pytest.param(CL_BRANCH_NO_SUBSECTION, id="no-subsection"),
        ],
    )
    def test_union_conflict_keeps_the_plain_merge(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        branch_changelog: str,
    ) -> None:
        clone = _empty_base_repo(
            tmp_path, make_git_repo, branch_changelog=branch_changelog
        ).clone
        assert _freeze_check(clone) == 1

        result = sync_changelog(
            clone, "main", union_conflict=True, default_branch="trunk"
        )

        assert (result.state, result.inserted) == ("moved", ())
        assert _git_sandbox.git(clone, "log", "-1", "--format=%s") == (
            changelog_sync.UNION_COMMIT_MESSAGE
        )
        assert _freeze_check(clone) == 0


class TestAnswerRedactsBeforeCut:
    """``_answer`` redacts the detail before its head cut (#4043)."""

    def test_detail_straddling_the_cut_leaves_no_fragment(self) -> None:
        token = "ghp_" + "a" * 36
        detail = "x" * (changelog_sync._DETAIL_LIMIT - 20) + token
        result = changelog_sync._answer(
            changelog_sync.SyncState.UNAVAILABLE, None, None, detail=detail
        )
        assert "ghp_" not in result.detail
        assert "aaaa" not in result.detail
        assert "<redacted>" in result.detail

    def test_token_before_the_cut_is_redacted(self) -> None:
        token = "ghp_" + "a" * 36
        result = changelog_sync._answer(
            changelog_sync.SyncState.UNAVAILABLE,
            None,
            None,
            detail="error: " + token,
        )
        assert "ghp_" not in result.detail
        assert "<redacted>" in result.detail

    def test_escaped_json_assignment_before_cut_is_withheld(self) -> None:
        text = r"{\"password\": \"" + "X" * changelog_sync._DETAIL_LIMIT + r"\"}"
        result = changelog_sync._answer(
            changelog_sync.SyncState.UNAVAILABLE, None, None, detail=text
        )
        assert "XXXX" not in result.detail
        assert "withheld" in result.detail
