"""``cw.read_only_guard._snapshot``: the before/after state of a read-only turn (#4249).

Generalizes the retired ``worktree_state`` (#2791 G4); its cases moved here.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw.exceptions import CwError
from cw.read_only_guard import (
    AUTHORITATIVE_CW_ARTIFACTS,
    _snapshot,
    diff_snapshots,
    scratch_snapshot,
    take_snapshot,
)
from cw.read_only_guard._snapshot import ABSENT, path_digest, scratch_diff
from tests._shared.git_repos import commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable

_SRC = Path(__file__).resolve().parents[1] / "src" / "cw"
_TOL = frozenset({"tol.txt"})


@pytest.fixture
def repo(make_git_repo: Callable[..., Path]) -> Path:
    return make_git_repo("wt")


class TestWorktreeStateCases:
    """The cases the retired ``worktree_state`` carried (#2791 G4, #3693)."""

    def test_clean_repo_is_clean_at_head(self, repo: Path) -> None:
        snap = take_snapshot(repo)
        assert snap.head == git_in(repo, "rev-parse", "HEAD")
        assert snap.status == ()
        assert snap.clean
        assert snap.branch == "refs/heads/main"

    def test_a_file_write_changes_the_status(self, repo: Path) -> None:
        before = take_snapshot(repo)
        (repo / "new.txt").write_text("x\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert after.head == before.head
        assert after.status == (("??", ("new.txt",)),)
        assert after != before
        assert not after.clean

    def test_a_commit_changes_the_head(self, repo: Path) -> None:
        before = take_snapshot(repo)
        commit_tracked_file(repo, "a.py")
        after = take_snapshot(repo)
        assert after.head != before.head
        assert after.status == ()
        assert diff_snapshots(before, after).describe().startswith("HEAD ")

    def test_a_git_failure_raises_cw_error(self, tmp_path: Path) -> None:
        not_a_repo = tmp_path / "plain"
        not_a_repo.mkdir()
        with pytest.raises(CwError, match="Cannot read the git state"):
            take_snapshot(not_a_repo)

    def test_tolerated_dirty_path_is_filtered_from_status_and_digests(
        self, repo: Path
    ) -> None:
        (repo / "tol.txt").write_text("x\n", encoding="utf-8")
        before = take_snapshot(repo, tolerated=_TOL)
        (repo / "tol.txt").write_text("y\n", encoding="utf-8")
        after = take_snapshot(repo, tolerated=_TOL)
        assert after == before
        assert before.status == ()
        assert before.digests == ()

    def test_tolerated_path_is_filtered_from_the_index_digest(self, repo: Path) -> None:
        before = take_snapshot(repo, tolerated=_TOL)
        (repo / "tol.txt").write_text("x\n", encoding="utf-8")
        git_in(repo, "add", "tol.txt")
        assert take_snapshot(repo, tolerated=_TOL) == before
        assert take_snapshot(repo).index_digest != before.index_digest

    def test_different_dirty_path_stays_with_tolerance(self, repo: Path) -> None:
        (repo / "other.txt").write_text("x\n", encoding="utf-8")
        snap = take_snapshot(repo, tolerated=_TOL)
        assert snap.status == (("??", ("other.txt",)),)

    def test_head_move_is_still_reported_with_tolerance(self, repo: Path) -> None:
        before = take_snapshot(repo, tolerated=_TOL)
        commit_tracked_file(repo, "a.py")
        assert take_snapshot(repo, tolerated=_TOL).head != before.head

    def test_log_tolerated_warns_once_per_tolerated_path(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (repo / "tol.txt").write_text("x\n", encoding="utf-8")
        with caplog.at_level("WARNING", logger="cw.tolerated_paths"):
            take_snapshot(repo, tolerated=_TOL, log_tolerated=True)
        warnings = [r for r in caplog.records if r.name == "cw.tolerated_paths"]
        assert len(warnings) == 1
        assert warnings[0].args == ("tol.txt", "post_review_mutation")

    def test_default_call_does_not_log_tolerated(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (repo / "tol.txt").write_text("x\n", encoding="utf-8")
        with caplog.at_level("WARNING", logger="cw.tolerated_paths"):
            take_snapshot(repo, tolerated=_TOL)
        assert [r for r in caplog.records if r.name == "cw.tolerated_paths"] == []


class TestWhatASnapshotSees:
    def test_an_edit_to_an_already_dirty_file_changes_only_the_digest(
        self, repo: Path
    ) -> None:
        commit_tracked_file(repo, "a.py", "x = 1\n")
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        before = take_snapshot(repo)
        (repo / "a.py").write_text("x = 3\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert after.status == before.status
        assert after != before
        diff = diff_snapshots(before, after)
        assert diff.status_lines == ()
        assert diff.describe() == "content changed: a.py"

    def test_a_branch_switch_is_seen(self, repo: Path) -> None:
        before = take_snapshot(repo)
        git_in(repo, "checkout", "-q", "-b", "other")
        after = take_snapshot(repo)
        assert after.head == before.head
        assert after.branch == "refs/heads/other"
        assert after != before

    def test_detached_head_has_no_branch(self, repo: Path) -> None:
        git_in(repo, "checkout", "-q", "--detach")
        assert take_snapshot(repo).branch is None

    def test_staging_changes_the_index_digest(self, repo: Path) -> None:
        commit_tracked_file(repo, "a.py", "x = 1\n")
        (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
        before = take_snapshot(repo)
        git_in(repo, "add", "a.py")
        after = take_snapshot(repo)
        assert after.index_digest != before.index_digest

    def test_assume_unchanged_flag_changes_the_index_digest(self, repo: Path) -> None:
        commit_tracked_file(repo, "a.py", "x = 1\n")
        before = take_snapshot(repo)
        git_in(repo, "update-index", "--assume-unchanged", "a.py")
        after = take_snapshot(repo)
        assert after.index_digest != before.index_digest

    def test_an_unfinished_operation_marker_is_seen(self, repo: Path) -> None:
        head = git_in(repo, "rev-parse", "HEAD")
        git_in(repo, "update-ref", "CHERRY_PICK_HEAD", head)
        snap = take_snapshot(repo)
        assert snap.operations == ("CHERRY_PICK_HEAD",)
        assert not snap.clean

    def test_symlink_mode_deletion_and_rename_are_seen(self, repo: Path) -> None:
        commit_tracked_file(repo, "a.py", "x = 1\n")
        commit_tracked_file(repo, "b.py", "y = 1\n")
        commit_tracked_file(repo, "c.sh", "echo\n")
        before = take_snapshot(repo)
        (repo / "link").symlink_to("a.py")
        (repo / "c.sh").chmod(0o755)
        (repo / "a.py").unlink()
        git_in(repo, "mv", "b.py", "d.py")
        after = take_snapshot(repo)
        digests = dict(after.digests)
        assert digests["link"] == "link:a.py"
        assert digests["c.sh"].startswith("755:")
        assert digests["a.py"] == ABSENT
        assert {"b.py", "d.py"} <= set(after.status_paths())
        lines = diff_snapshots(before, after).status_lines
        assert "R  b.py -> d.py" in lines

    def test_a_nested_repo_directory_entry_gets_a_tree_digest(
        self, repo: Path, make_git_repo: Callable[..., Path]
    ) -> None:
        nested = make_git_repo("nested", base=repo)
        (nested / "f.txt").write_text("x\n", encoding="utf-8")
        digests = dict(take_snapshot(repo).digests)
        assert digests["nested/"].startswith("dir:")

    def test_a_path_with_a_newline_is_c_quoted_in_status_lines(
        self, repo: Path
    ) -> None:
        (repo / "a\nb.txt").write_text("x\n", encoding="utf-8")
        before = take_snapshot(repo)
        (repo / "c.txt").write_text("x\n", encoding="utf-8")
        lines = diff_snapshots(take_snapshot(repo), before).status_lines
        assert lines == ("?? c.txt",)
        assert diff_snapshots(take_snapshot(repo), before).paths == ("c.txt",)
        assert ("??", ("a\nb.txt",)) in before.status


class TestArtifacts:
    def test_a_plan_md_change_is_a_change(self, repo: Path) -> None:
        git_in(repo, "config", "core.excludesFile", str(repo.parent / "none"))
        (repo / ".git" / "info" / "exclude").write_text(".cw/\n", encoding="utf-8")
        before = take_snapshot(repo)
        assert dict(before.artifacts)[".cw/plan.md"] == ABSENT
        (repo / ".cw").mkdir()
        (repo / ".cw" / "plan.md").write_text("# plan\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert after.status == ()
        assert after != before
        assert diff_snapshots(before, after).paths == (".cw/plan.md",)

    def test_a_round_verdict_file_is_hashed(self, repo: Path) -> None:
        (repo / ".git" / "info" / "exclude").write_text(".cw/\n", encoding="utf-8")
        before = take_snapshot(repo)
        rounds = repo / ".cw" / "review-convergence"
        rounds.mkdir(parents=True)
        (rounds / "round-1-verdict.json").write_text("{}", encoding="utf-8")
        after = take_snapshot(repo)
        assert after != before
        assert ".cw/review-convergence/round-1-verdict.json" in dict(after.artifacts)

    def test_authored_paths_are_left_out_of_the_artifacts_only(
        self, repo: Path
    ) -> None:
        (repo / ".git" / "info" / "exclude").write_text(".cw/\n", encoding="utf-8")
        authored = frozenset({".cw/plan-draft.md"})
        before = take_snapshot(repo, authored=authored)
        default = take_snapshot(repo)
        assert ".cw/plan-draft.md" not in dict(before.artifacts)
        assert ".cw/plan.md" in dict(before.artifacts)
        assert ".cw/plan-draft.md" in dict(default.artifacts)
        (repo / ".cw").mkdir()
        (repo / ".cw" / "plan-draft.md").write_text("# draft\n", encoding="utf-8")
        assert take_snapshot(repo, authored=authored) == before
        assert take_snapshot(repo) != default
        git_in(repo, "add", "-f", ".cw/plan-draft.md")
        staged = take_snapshot(repo, authored=authored)
        assert staged.index_digest != before.index_digest
        assert staged.status != before.status

    def test_other_cw_files_and_ignored_caches_are_not_a_change(
        self, repo: Path
    ) -> None:
        (repo / ".git" / "info" / "exclude").write_text(".cw/\n", encoding="utf-8")
        before = take_snapshot(repo)
        (repo / ".cw" / "tmp").mkdir(parents=True)
        (repo / ".cw" / "tmp" / "scratch.txt").write_text("x\n", encoding="utf-8")
        cache = repo / ".pytest_cache"
        cache.mkdir()
        (cache / ".gitignore").write_text("*\n", encoding="utf-8")
        (cache / "v.txt").write_text("x\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert after == before
        assert ".pytest_cache/" in after.ignored_entries
        assert ".cw/" in after.ignored_entries

    def test_ignored_entries_do_not_affect_equality(self, repo: Path) -> None:
        (repo / ".git" / "info" / "exclude").write_text("*.log\n", encoding="utf-8")
        before = take_snapshot(repo)
        (repo / "x.log").write_text("x\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert after == before
        assert "x.log" in after.ignored_entries
        assert "x.log" not in before.ignored_entries


class TestIgnoreSources:
    def test_info_exclude_change_is_seen(self, repo: Path) -> None:
        before = take_snapshot(repo)
        (repo / ".git" / "info" / "exclude").write_text("*.env\n", encoding="utf-8")
        assert diff_snapshots(before, take_snapshot(repo)).paths == ("info/exclude",)

    def test_core_excludes_file_content_and_value_are_seen(self, repo: Path) -> None:
        first = repo.parent / "ignore-a"
        first.write_text("a\n", encoding="utf-8")
        git_in(repo, "config", "core.excludesFile", str(first))
        before = take_snapshot(repo)
        first.write_text("b\n", encoding="utf-8")
        content = take_snapshot(repo)
        assert content != before
        second = repo.parent / "ignore-b"
        second.write_text("b\n", encoding="utf-8")
        git_in(repo, "config", "core.excludesFile", str(second))
        value = take_snapshot(repo)
        assert value != content
        assert diff_snapshots(content, value).paths == ("core.excludesFile",)

    def test_unset_core_excludes_file_uses_the_xdg_default(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        before = take_snapshot(repo)
        default = tmp_path / "xdg" / "git" / "ignore"
        default.parent.mkdir(parents=True)
        default.write_text("*.env\n", encoding="utf-8")
        assert take_snapshot(repo) != before

    def test_tracked_gitignore_change_is_seen(self, repo: Path) -> None:
        commit_tracked_file(repo, ".gitignore", "a\n")
        before = take_snapshot(repo)
        (repo / ".gitignore").write_text("a\n*.env\n", encoding="utf-8")
        assert ".gitignore" in diff_snapshots(before, take_snapshot(repo)).paths

    def test_untracked_gitignore_is_seen(self, repo: Path) -> None:
        before = take_snapshot(repo)
        (repo / "sub").mkdir()
        (repo / "sub" / ".gitignore").write_text("*.env\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert "sub/.gitignore" in dict(after.ignore_sources)
        assert after != before

    def test_ignored_but_visible_gitignore_is_a_source(self, repo: Path) -> None:
        (repo / ".git" / "info" / "exclude").write_text(
            ".gitignore\n", encoding="utf-8"
        )
        before = take_snapshot(repo)
        (repo / ".gitignore").write_text("*.env\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert ".gitignore" in dict(after.ignore_sources)
        assert after != before

    def test_root_gitignore_that_ignores_itself_is_a_source(self, repo: Path) -> None:
        before = take_snapshot(repo)
        (repo / ".gitignore").write_text(".gitignore\n*.env\n", encoding="utf-8")
        after = take_snapshot(repo)
        assert ".gitignore" in dict(after.ignore_sources)
        assert after != before

    def test_tolerated_gitignore_is_not_a_source(self, repo: Path) -> None:
        tolerated = frozenset({".gitignore"})
        before = take_snapshot(repo, tolerated=tolerated)
        (repo / ".gitignore").write_text("*.env\n", encoding="utf-8")
        assert take_snapshot(repo, tolerated=tolerated) == before


class TestScratchSnapshot:
    def test_excluded_names_are_ignored_and_a_stray_file_is_seen(
        self, tmp_path: Path
    ) -> None:
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        exclude = frozenset({"result.json"})
        before = scratch_snapshot(scratch, exclude)
        (scratch / "result.json").write_text("{}", encoding="utf-8")
        assert scratch_snapshot(scratch, exclude) == before
        (scratch / "sub").mkdir()
        (scratch / "sub" / "stray.txt").write_text("x", encoding="utf-8")
        (scratch / "dirlink").symlink_to(scratch / "sub")
        after = scratch_snapshot(scratch, exclude)
        assert scratch_diff(before, after) == ("dirlink", "sub/stray.txt")

    def test_a_missing_root_raises(self, tmp_path: Path) -> None:
        with pytest.raises(CwError, match="scratch directory"):
            scratch_snapshot(tmp_path / "gone", frozenset())

    def test_path_digest_of_a_missing_file_is_absent(self, tmp_path: Path) -> None:
        assert path_digest(tmp_path / "none") == ABSENT


# --- R5: every `.cw` plan or ledger path constant is authoritative -----------

#: Recursion guard for name-to-name chains in a module.
_MAX_NAME_DEPTH = 5
_PATHLIKE = re.compile(r"^[\w./-]+$")
_PLAN_OR_LEDGER = re.compile(
    r"^(plan\.md|plan-draft\.md|.*convergence.*\.json|.*ledger.*\.json|.*verdict.*\.json)$"
)


def _module_names(tree: ast.Module) -> dict[str, ast.expr]:
    names: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                names[target.id] = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            names[node.target.id] = node.value
    return names


def _call_parts(
    node: ast.Call, names: dict[str, ast.expr], depth: int
) -> list[str] | None:
    if not (isinstance(node.func, ast.Name) and node.func.id == "Path"):
        return None
    parts = [_path_value(arg, names, depth + 1) for arg in node.args]
    if any(part is None for part in parts):
        return None
    return [piece for part in parts if part is not None for piece in part]


def _div_parts(
    node: ast.BinOp, names: dict[str, ast.expr], depth: int
) -> list[str] | None:
    right = _path_value(node.right, names, depth + 1)
    if right is None:
        return None
    return (_path_value(node.left, names, depth + 1) or []) + right


def _path_value(
    node: ast.expr, names: dict[str, ast.expr], depth: int = 0
) -> list[str] | None:
    """The literal path parts of *node*, dropping leading non-literal operands."""
    parts: list[str] | None = None
    if depth > _MAX_NAME_DEPTH:
        parts = None
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        parts = [node.value]
    elif isinstance(node, ast.Name) and node.id in names:
        parts = _path_value(names[node.id], names, depth + 1)
    elif isinstance(node, ast.Call):
        parts = _call_parts(node, names, depth)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        parts = _div_parts(node, names, depth)
    return parts


def _scan_cw_plan_and_ledger_paths() -> set[str]:
    found: set[str] = set()
    for path in sorted(_SRC.rglob("*.py")):
        if "read_only_guard" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = _module_names(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.expr):
                continue
            parts = _path_value(node, names)
            if not parts or not all(_PATHLIKE.match(part) for part in parts):
                continue
            joined = Path(*parts).as_posix()
            is_cw = joined.startswith(".cw/") or joined == ".claude/review-verdict.json"
            if is_cw and _PLAN_OR_LEDGER.match(Path(joined).name):
                found.add(joined)
    return found


def test_every_cw_plan_or_ledger_path_constant_is_authoritative() -> None:
    found = _scan_cw_plan_and_ledger_paths()
    assert found <= set(AUTHORITATIVE_CW_ARTIFACTS), sorted(
        found - set(AUTHORITATIVE_CW_ARTIFACTS)
    )
    # The scan must see every current entry, so it cannot pass by matching nothing.
    assert found == set(AUTHORITATIVE_CW_ARTIFACTS)


def test_an_unreadable_subdirectory_fails_the_walk(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        with pytest.raises(PermissionError):
            _snapshot._walk_files(tmp_path)
    finally:
        locked.chmod(0o700)
