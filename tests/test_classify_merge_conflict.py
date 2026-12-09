"""Tests for .claude/scripts/classify_merge_conflict.py (#1850, #3930).

Uses importlib to load the script directly (it lives outside the src/ tree),
mirroring ``tests/test_check_plan_scope_conformance.py``'s loader pattern.

Every case that expects a resolution builds its conflict with a real
``git merge`` (``_merge``), because the script now reads the index stages and
re-renders the merge with ``git merge-file``; a literal string has no index
entry and would be refused for that reason alone. Literal fixtures remain only
for the shapes the script refuses before it runs git.

The behaviour under test is deliberately fail-closed: the resolver may only
write when *every* conflict block in *every* named file classifies safe and
its merge-base span is empty. Half of this file is refusal coverage.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import ANY

import pytest

from tests import _git_sandbox
from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.release_cut

# ---------------------------------------------------------------------------
# Script loader
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "classify_merge_conflict.py"


def _load_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("classify_merge_conflict", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("classify_merge_conflict", mod)
    spec.loader.exec_module(mod)
    return mod


_mod = _load_module()


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _conflict(ours: list[str], theirs: list[str]) -> str:
    """Render one conflict-marker block exactly as git leaves it on disk."""
    lines = ["<<<<<<< HEAD", *ours, "=======", *theirs, ">>>>>>> origin/main"]
    return "\n".join(lines) + "\n"


def _put(repo: Path, rel: str, content: str | bytes) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")


def _merge(
    make_git_repo: Callable[..., Path],
    name: str,
    files: dict[str, tuple[str | bytes | None, str | bytes, str | bytes]],
    *,
    renames: dict[str, str] | None = None,
    config: dict[str, str] | None = None,
    expect_conflict: bool = True,
) -> Path:
    """Build a real merge: bases on main, theirs on a branch, ours on main.

    ``files`` maps path -> (base | None, ours, theirs). ``None`` base means the
    path is added on both sides (add/add, no merge-base version). ``renames``
    moves the theirs copy with ``git mv`` before writing its content.
    """
    repo = make_git_repo(name)
    for key, value in (config or {}).items():
        git_in(repo, "config", key, value)
    bases = {p: b for p, (b, _o, _t) in files.items() if b is not None}
    for rel, content in bases.items():
        _put(repo, rel, content)
    if bases:
        git_in(repo, "add", "-A")
        git_in(repo, "commit", "-m", "base")
    git_in(repo, "checkout", "-b", "theirs")
    for old, new in (renames or {}).items():
        (repo / new).parent.mkdir(parents=True, exist_ok=True)
        git_in(repo, "mv", old, new)
    for rel, (_b, _o, theirs) in files.items():
        _put(repo, (renames or {}).get(rel, rel), theirs)
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-m", "theirs")
    git_in(repo, "checkout", "main")
    for rel, (_b, ours, _t) in files.items():
        _put(repo, rel, ours)
    git_in(repo, "add", "-A")
    git_in(repo, "commit", "-m", "ours")
    result = _git_sandbox.run("merge", "--no-edit", "theirs", cwd=repo, check=False)
    assert result.returncode == (1 if expect_conflict else 0), result.stdout
    return repo


def _resolve(
    monkeypatch: pytest.MonkeyPatch,
    repo: Path,
    rels: list[str],
    *,
    json_flag: bool = True,
) -> tuple[int, str]:
    """Run the resolver in *repo* on repo-relative paths, returning (code, stdout)."""
    monkeypatch.chdir(repo)
    listing = repo.parent / f"{repo.name}-conflicted.txt"
    listing.write_text("\n".join(rels) + "\n", encoding="utf-8")
    argv = ["resolve", "--conflicted-files", str(listing)]
    if json_flag:
        argv.append("--json")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = _mod.main(argv)
    return code, buf.getvalue()


def _blocks(repo: Path, rel: str) -> list[tuple[list[str], list[str]]]:
    """The working file's conflict blocks as (ours, theirs), in file order."""
    segments = _mod.parse_segments((repo / rel).read_text(encoding="utf-8"))
    return [(s.ours, s.theirs) for s in segments if isinstance(s, _mod.ConflictBlock)]


def _literal(tmp_path: Path, name: str, content: str) -> Path:
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _listing(tmp_path: Path, paths: list[Path]) -> Path:
    listing = tmp_path / "conflicted.txt"
    listing.write_text("\n".join(str(p) for p in paths) + "\n", encoding="utf-8")
    return listing


def _run_literal(tmp_path: Path, paths: list[Path]) -> tuple[int, str]:
    argv = ["resolve", "--conflicted-files", str(_listing(tmp_path, paths)), "--json"]
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = _mod.main(argv)
    return code, buf.getvalue()


_NO_DETAIL = "<no detail key>"
_BLANK_SIDE = "blank_side_block"
_BASE_LINES = "base_lines_removed_or_changed"
_SHARED_OUTSIDE = "shared_lines_outside_block"
_UNVERIFIABLE = "merge_base_unverifiable"
_UNSAFE_SHAPE = "overlapping_change_in_non_doc_path"
_NO_STAGE_1 = "no merge-base version (index stage 1) of this path"
_PROJECTION_MISMATCH = "working file does not match a diff3 re-render of the index"
_NO_SINGLE_HUNK = "block does not match exactly one diff3 hunk"
_SHARED_OUTSIDE_DETAIL = (
    "git kept lines both sides share outside this block, and they do not fit"
    " its category"
)


def _base_lines_detail(count: int) -> str:
    return f"{count} merge-base line(s) in this block's span were removed or changed"


def _assert_refused(
    run: Callable[[], tuple[int, str]],
    files: list[Path],
    expected: list[tuple[int | None, str, object]],
) -> list[dict[str, object]]:
    """Run the resolver and assert a complete refusal that wrote nothing.

    *expected* is the whole entry list as (block, reason, detail), with
    ``_NO_DETAIL`` for an entry that must carry no ``detail`` key. The bytes of
    *files* must be the same after the run. Returns the entries.
    """
    before = [path.read_bytes() for path in files]
    code, out = run()
    assert code == 1, out
    verdict = json.loads(out)
    assert verdict["safe"] is False
    entries = [entry for f in verdict["files"] for entry in f["unsafe_blocks"]]
    actual = [(e["block"], e["reason"], e.get("detail", _NO_DETAIL)) for e in entries]
    assert actual == expected
    assert [path.read_bytes() for path in files] == before
    return entries


# stderr of a `git merge-file` usage failure, captured from git 2.56.0 with the
# option name changed to the one a git older than 2.44 does not know.
_USAGE_ERROR = "error: unknown option `diff-algorithm=histogram'\n"
_USAGE_BLOCK = """\
usage: git merge-file [<options>] [-L <name1> [-L <orig> [-L <name2>]]] \
<file1> <orig-file> <file2>

    -p, --[no-]stdout     send results to standard output
    --[no-]object-id      use object IDs instead of filenames
    --[no-]diff3          use a diff3 based merge
    --[no-]zdiff3         use a zealous diff3 based merge
    --[no-]ours           for conflicts, use our version
    --[no-]theirs         for conflicts, use their version
    --[no-]union          for conflicts, use a union version
    --diff-algorithm <algorithm>
                          choose a diff algorithm
    --[no-]marker-size <n>
                          for conflicts, use this marker size
    -q, --[no-]quiet      do not warn about conflicts
    -L <name>             set labels for file1/orig-file/file2
"""


def _fail_git(
    monkeypatch: pytest.MonkeyPatch,
    real_run: Callable[..., subprocess.CompletedProcess[str]],
    subcommand: str,
    stderr: str,
) -> None:
    """Make the script's `git <subcommand>` exit 129 with *stderr*."""

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if subcommand in argv:
            return subprocess.CompletedProcess(argv, 129, "", stderr)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(_mod.subprocess, "run", run)


IMPORT_BASE = (
    "from __future__ import annotations\n\n\ndef main() -> None:\n    return None\n"
)
IMPORT_OURS = (
    "from __future__ import annotations\n\nimport json\nimport sys\n\n\n"
    "def main() -> None:\n    return None\n"
)
IMPORT_THEIRS = (
    "from __future__ import annotations\n\nimport json\nimport os\n\n\n"
    "def main() -> None:\n    return None\n"
)


# ---------------------------------------------------------------------------
# Happy path: real merges with an empty merge-base span
# ---------------------------------------------------------------------------


def test_doc_append_resolves_both_sections(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "doc-append",
        {
            "CHANGELOG.md": (
                "# Changelog\n",
                "# Changelog\n\n## Added\n- ours: a thing\n",
                "# Changelog\n\n## Fixed\n- theirs: another thing\n",
            )
        },
    )
    assert _blocks(repo, "CHANGELOG.md") == [
        (["## Added", "- ours: a thing"], ["## Fixed", "- theirs: another thing"])
    ]
    code, out = _resolve(monkeypatch, repo, ["CHANGELOG.md"])
    assert code == 0, out
    verdict = json.loads(out)
    assert verdict["categories"] == {"doc_append": 1}
    resolved = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## Added" in resolved
    assert "## Fixed" in resolved
    assert "<<<<<<<" not in resolved
    assert "=======" not in resolved
    assert ">>>>>>>" not in resolved


def test_import_union_dedupes_and_unions(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "import-union",
        {"src/pkg/mod.py": (IMPORT_BASE, IMPORT_OURS, IMPORT_THEIRS)},
    )
    assert _blocks(repo, "src/pkg/mod.py") == [(["import sys"], ["import os"])]
    code, out = _resolve(monkeypatch, repo, ["src/pkg/mod.py"])
    assert code == 0, out
    assert json.loads(out)["categories"]["import_union"] == 1
    # Git moved the shared ``import json`` out of the block; it is an import,
    # so the whole diff3 hunk still fits the category and the block resolves.
    assert (repo / "src/pkg/mod.py").read_text(encoding="utf-8") == (
        "from __future__ import annotations\n\nimport json\nimport sys\nimport os\n\n\n"
        "def main() -> None:\n    return None\n"
    )


def test_import_union_resolves_with_other_edits_in_the_file(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = (
        "import os\n\n\ndef a():\n    return 1\n\n\ndef b():\n    return 2\n\n\n# end\n"
    )
    ours = base.replace("import os\n", "import os\nimport re\n").replace(
        "return 1\n", "return 10\n"
    )
    theirs = base.replace("import os\n", "import os\nimport sys\n").replace(
        "# end\n", ""
    )
    path = "src/pkg/mod.py"
    repo = _merge(make_git_repo, "import-other-edits", {path: (base, ours, theirs)})
    assert _blocks(repo, path) == [(["import re"], ["import sys"])]
    code, out = _resolve(monkeypatch, repo, [path])
    assert code == 0, out
    assert json.loads(out)["categories"] == {"import_union": 1}
    assert (repo / path).read_text(encoding="utf-8") == (
        "import os\nimport re\nimport sys\n\n\ndef a():\n    return 10\n\n\n"
        "def b():\n    return 2\n\n\n"
    )


def test_resolve_block_dedupes_within_a_block() -> None:
    """Git trims a shared import out of a real block, so pin dedupe directly."""
    merged = _mod.resolve_block(
        "import_union", ["import json", "import sys"], ["import json", "import os"]
    )
    assert merged == ["import json", "import sys", "import os"]


def test_docs_append_resolves(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "docs-append",
        {
            "docs/sub/notes.md": (
                "intro line\nfoot line\n",
                "intro line\nours note\nfoot line\n",
                "intro line\ntheirs note\nfoot line\n",
            )
        },
    )
    assert _blocks(repo, "docs/sub/notes.md") == [(["ours note"], ["theirs note"])]
    code, out = _resolve(monkeypatch, repo, ["docs/sub/notes.md"])
    assert code == 0, out
    assert (repo / "docs/sub/notes.md").read_text(encoding="utf-8") == (
        "intro line\nours note\ntheirs note\nfoot line\n"
    )


def test_multi_file_all_safe_resolves_all(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "multi-safe",
        {
            "CHANGELOG.md": (
                "# Changelog\n",
                "# Changelog\n\n## Added\n- ours\n",
                "# Changelog\n\n## Fixed\n- theirs\n",
            ),
            "src/pkg/mod.py": (IMPORT_BASE, IMPORT_OURS, IMPORT_THEIRS),
        },
    )
    assert _blocks(repo, "CHANGELOG.md") == [
        (["## Added", "- ours"], ["## Fixed", "- theirs"])
    ]
    assert _blocks(repo, "src/pkg/mod.py") == [(["import sys"], ["import os"])]
    code, out = _resolve(monkeypatch, repo, ["CHANGELOG.md", "src/pkg/mod.py"])
    assert code == 0, out
    verdict = json.loads(out)
    assert sorted(verdict["resolved_files"]) == ["CHANGELOG.md", "src/pkg/mod.py"]
    assert verdict["categories"] == {"doc_append": 1, "import_union": 1}
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == (
        "# Changelog\n\n## Added\n- ours\n## Fixed\n- theirs\n"
    )
    assert (repo / "src/pkg/mod.py").read_text(encoding="utf-8") == (
        "from __future__ import annotations\n\nimport json\nimport sys\nimport os\n\n\n"
        "def main() -> None:\n    return None\n"
    )


def test_lines_removed_elsewhere_in_the_file_do_not_refuse_the_block(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = "keep1\nkeep2\nkeep3\nkeep4\nkeep5\nkeep6\nkeep7\nkeep8\nend\n"
    without_keep1 = base.replace("keep1\n", "", 1)
    for side in ("ours", "theirs"):
        ours = without_keep1 if side == "ours" else base
        theirs = without_keep1 if side == "theirs" else base
        ours = ours.replace("end\n", "end\nours note\n")
        theirs = theirs.replace("end\n", "end\ntheirs note\n")
        repo = _merge(
            make_git_repo,
            f"distant-{side}",
            {"docs/notes.md": (base, ours, theirs)},
        )
        assert _blocks(repo, "docs/notes.md") == [(["ours note"], ["theirs note"])]
        code, out = _resolve(monkeypatch, repo, ["docs/notes.md"])
        assert code == 0, out
        # The same text for either side: both notes kept, ``keep1`` stays removed.
        assert (repo / "docs/notes.md").read_text(encoding="utf-8") == (
            "keep2\nkeep3\nkeep4\nkeep5\nkeep6\nkeep7\nkeep8\nend\n"
            "ours note\ntheirs note\n"
        )


@pytest.mark.parametrize("side", ["ours", "theirs"])
def test_import_union_refused_when_the_span_has_base_lines(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    base = "import alpha\nimport beta\nprint(1)\n"
    deleting = "import alpha\nprint(1)\n"
    renaming = "import alpha2\nimport beta\nprint(1)\n"
    ours, theirs = (deleting, renaming) if side == "ours" else (renaming, deleting)
    repo = _merge(
        make_git_repo, f"import-refuse-{side}", {"src/pkg/x.py": (base, ours, theirs)}
    )
    kept, renamed = ["import alpha"], ["import alpha2", "import beta"]
    expected = (kept, renamed) if side == "ours" else (renamed, kept)
    assert _blocks(repo, "src/pkg/x.py") == [expected]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/x.py"]),
        [repo / "src/pkg/x.py"],
        [(1, _BASE_LINES, _base_lines_detail(2))],
    )


@pytest.mark.parametrize("side", ["ours", "theirs"])
def test_docs_append_refused_when_the_span_has_base_lines(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    base = "alpha line\nbeta line\nprint done\n"
    deleting = "alpha line\nprint done\n"
    renaming = "alpha line changed\nbeta line\nprint done\n"
    ours, theirs = (deleting, renaming) if side == "ours" else (renaming, deleting)
    repo = _merge(
        make_git_repo, f"docs-refuse-{side}", {"docs/notes.md": (base, ours, theirs)}
    )
    kept, renamed = ["alpha line"], ["alpha line changed", "beta line"]
    expected = (kept, renamed) if side == "ours" else (renamed, kept)
    assert _blocks(repo, "docs/notes.md") == [expected]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/notes.md"]),
        [repo / "docs/notes.md"],
        [(1, _BASE_LINES, _base_lines_detail(2))],
    )


def test_only_the_failing_block_is_reported(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = (
        "import os\na = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n"
        "import old_name\ntail = 0\n"
    )
    ours = (
        "import os\nimport re\na = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n"
        "import new_a\ntail = 0\n"
    )
    theirs = (
        "import os\nimport sys\na = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n"
        "import new_b\ntail = 0\n"
    )
    repo = _merge(
        make_git_repo, "only-failing", {"src/pkg/two.py": (base, ours, theirs)}
    )
    assert _blocks(repo, "src/pkg/two.py") == [
        (["import re"], ["import sys"]),
        (["import new_a"], ["import new_b"]),
    ]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/two.py"]),
        [repo / "src/pkg/two.py"],
        [(2, _BASE_LINES, _base_lines_detail(1))],
    )


def test_add_add_import_shape_is_unverifiable_as_a_file(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "add-add-import",
        {"src/pkg/new.py": (None, "import a\n", "import b\n")},
    )
    assert _blocks(repo, "src/pkg/new.py") == [(["import a"], ["import b"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/new.py"]),
        [repo / "src/pkg/new.py"],
        [(None, _UNVERIFIABLE, _NO_STAGE_1)],
    )


def test_add_add_docs_shape_is_unverifiable_as_a_file(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "add-add-docs",
        {"docs/fresh.md": (None, "ours prose\n", "theirs prose\n")},
    )
    assert _blocks(repo, "docs/fresh.md") == [(["ours prose"], ["theirs prose"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/fresh.md"]),
        [repo / "docs/fresh.md"],
        [(None, _UNVERIFIABLE, _NO_STAGE_1)],
    )


def test_two_nearby_inserts_joined_by_git_are_unverifiable(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git joins two diff3 hunks into one working block, which no hunk contains."""
    path = "docs/j.md"
    repo = _merge(
        make_git_repo,
        "joined-inserts",
        {path: ("k1\nk2\nk3\n", "k1\no1\nk2\no2\nk3\n", "k1\nt1\nk2\nt2\nk3\n")},
    )
    assert _blocks(repo, path) == [(["o1", "k2", "o2"], ["t1", "k2", "t2"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, [path]),
        [repo / path],
        [(1, _UNVERIFIABLE, _NO_SINGLE_HUNK)],
    )


def test_add_add_superset_shape_is_refused_as_a_blank_side_block(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "src/pkg/new.py"
    repo = _merge(
        make_git_repo,
        "add-add-superset",
        {path: (None, "alpha\nbeta\nomega\n", "alpha\nbeta\ngamma\nomega\n")},
    )
    assert _blocks(repo, path) == [([], ["gamma"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, [path]),
        [repo / path],
        [(1, _BLANK_SIDE, _NO_DETAIL)],
    )


def test_markers_without_an_unmerged_index_entry_are_unverifiable(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    literal = _literal(tmp_path, "CHANGELOG.md", _conflict(["## A"], ["## B"]))
    # No ``detail`` assertion here: tmp_path may itself sit inside a repo.
    _assert_refused(
        lambda: _run_literal(tmp_path, [literal]),
        [literal],
        [(None, _UNVERIFIABLE, ANY)],
    )

    repo = _merge(
        make_git_repo,
        "resolved-by-hand",
        {"docs/hand.md": ("base\n", "base\nours\n", "base\ntheirs\n")},
        expect_conflict=True,
    )
    assert _blocks(repo, "docs/hand.md") == [(["ours"], ["theirs"])]
    git_in(repo, "add", "docs/hand.md")
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/hand.md"]),
        [repo / "docs/hand.md"],
        [(None, _UNVERIFIABLE, "not an unmerged path with both sides in the index")],
    )


def test_a_working_file_edited_after_the_merge_is_unverifiable(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "edited-after",
        {
            "docs/edited.md": (
                "intro\nfoot\n",
                "intro\nours\nfoot\n",
                "intro\ntheirs\nfoot\n",
            )
        },
    )
    assert _blocks(repo, "docs/edited.md") == [(["ours"], ["theirs"])]
    target = repo / "docs/edited.md"
    target.write_text(
        target.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8"
    )
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/edited.md"]),
        [target],
        [(None, _UNVERIFIABLE, _PROJECTION_MISMATCH)],
    )


def test_a_git_failure_is_unverifiable(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "git-failure",
        {"docs/fail.md": ("base\n", "base\nours\n", "base\ntheirs\n")},
    )
    assert _blocks(repo, "docs/fail.md") == [(["ours"], ["theirs"])]
    real_run = subprocess.run

    def unlaunchable(*args: object, **kwargs: object) -> object:
        message = "boom"
        raise OSError(message)

    monkeypatch.setattr(_mod.subprocess, "run", unlaunchable)
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/fail.md"]),
        [repo / "docs/fail.md"],
        [(None, _UNVERIFIABLE, "could not run git: boom")],
    )

    _fail_git(monkeypatch, real_run, "merge-file", "unknown option")
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/fail.md"]),
        [repo / "docs/fail.md"],
        [(None, _UNVERIFIABLE, "git merge-file failed (exit 129): unknown option")],
    )


@pytest.mark.parametrize("subcommand", ["ls-files", "merge-file"])
def test_only_the_first_line_of_a_git_error_reaches_the_detail(
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    subcommand: str,
) -> None:
    """The codex caller keeps only the tail of the output: usage text must not."""
    repo = _merge(
        make_git_repo,
        f"git-usage-{subcommand}",
        {"docs/fail.md": ("base\n", "base\nours\n", "base\ntheirs\n")},
    )
    assert _blocks(repo, "docs/fail.md") == [(["ours"], ["theirs"])]
    assert len(_USAGE_BLOCK) > 500
    _fail_git(monkeypatch, subprocess.run, subcommand, _USAGE_ERROR + _USAGE_BLOCK)
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/fail.md"]),
        [repo / "docs/fail.md"],
        [
            (
                None,
                _UNVERIFIABLE,
                f"git {subcommand} failed (exit 129): {_USAGE_ERROR.rstrip()}",
            )
        ],
    )


def test_a_marker_like_base_line_is_unverifiable(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    marker_line = "=" * 40
    repo = _merge(
        make_git_repo,
        "marker-like",
        {
            "docs/marker.md": (
                f"top\n{marker_line}\nend\n",
                "top\nours line\nend\n",
                "top\ntheirs line\nend\n",
            )
        },
    )
    assert _blocks(repo, "docs/marker.md") == [(["ours line"], ["theirs line"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/marker.md"]),
        [repo / "docs/marker.md"],
        [(None, _UNVERIFIABLE, "diff3 render could not be parsed")],
    )


def test_a_non_utf8_merge_base_is_unverifiable(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "non-utf8",
        {
            "docs/latin.md": (
                b"top\ncaf\xe9\nend\n",
                "top\nours line\nend\n",
                "top\ntheirs line\nend\n",
            )
        },
    )
    assert _blocks(repo, "docs/latin.md") == [(["ours line"], ["theirs line"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/latin.md"]),
        [repo / "docs/latin.md"],
        [(None, _UNVERIFIABLE, "git output is not UTF-8")],
    )


def test_crlf_base_lines_are_still_refused(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = "import alpha\r\nimport beta\r\nprint(1)\r\n"
    deleting = "import alpha\r\nprint(1)\r\n"
    renaming = "import alpha2\r\nimport beta\r\nprint(1)\r\n"
    repo = _merge(
        make_git_repo, "crlf", {"src/pkg/crlf.py": (base, deleting, renaming)}
    )
    assert _blocks(repo, "src/pkg/crlf.py") == [
        (["import alpha"], ["import alpha2", "import beta"])
    ]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/crlf.py"]),
        [repo / "src/pkg/crlf.py"],
        [(1, _BASE_LINES, _base_lines_detail(2))],
    )


def test_append_to_a_base_without_trailing_newline_is_refused(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "no-trailing-newline",
        {"docs/tail.md": ("end", "end\nours\n", "end\ntheirs\n")},
    )
    assert _blocks(repo, "docs/tail.md") == [(["ours"], ["theirs"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/tail.md"]),
        [repo / "docs/tail.md"],
        [(1, _BASE_LINES, _base_lines_detail(1))],
    )


def test_repeated_identical_lines_with_base_lines_are_refused(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = "import a\nimport a\ny = 1\n"
    ours = "import b\nimport b\ny = 1\n"
    theirs = "import a\nimport c\ny = 1\n"
    repo = _merge(make_git_repo, "repeated", {"src/pkg/rep.py": (base, ours, theirs)})
    assert _blocks(repo, "src/pkg/rep.py") == [
        (["import b", "import b"], ["import a", "import c"])
    ]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/rep.py"]),
        [repo / "src/pkg/rep.py"],
        [(1, _BASE_LINES, _base_lines_detail(2))],
    )


def test_rename_with_content_conflict_is_checked_at_the_destination(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "".join(f"value_{i} = {i}\n" for i in range(14))
    base = f"{body}def f() -> int:\n    return 1\n"
    ours = "import re\n" + base
    theirs_content = "import sys\n" + base
    repo = _merge(
        make_git_repo,
        "rename",
        {"src/pkg/old.py": (base, ours, theirs_content)},
        renames={"src/pkg/old.py": "src/pkg/new.py"},
    )
    assert _blocks(repo, "src/pkg/new.py") == [(["import re"], ["import sys"])]
    code, out = _resolve(monkeypatch, repo, ["src/pkg/new.py"])
    assert code == 0, out
    assert json.loads(out)["resolved_files"] == ["src/pkg/new.py"]
    assert (repo / "src/pkg/new.py").read_text(encoding="utf-8") == (
        f"import re\nimport sys\n{base}"
    )


def test_user_diff_config_does_not_change_the_verdict(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _merge(
        make_git_repo,
        "user-config",
        {"src/pkg/mod.py": (IMPORT_BASE, IMPORT_OURS, IMPORT_THEIRS)},
    )
    assert _blocks(repo, "src/pkg/mod.py") == [(["import sys"], ["import os"])]
    git_in(repo, "config", "merge.conflictStyle", "zdiff3")
    git_in(repo, "config", "diff.algorithm", "patience")
    code, out = _resolve(monkeypatch, repo, ["src/pkg/mod.py"])
    assert code == 0, out
    assert json.loads(out)["categories"] == {"import_union": 1}
    assert (repo / "src/pkg/mod.py").read_text(encoding="utf-8") == (
        "from __future__ import annotations\n\nimport json\nimport sys\nimport os\n\n\n"
        "def main() -> None:\n    return None\n"
    )


def test_a_non_default_diff_algorithm_that_changes_the_markers_is_unverifiable(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = "import d\nimport d\nimport e\n"
    ours = "import e\nimport d\nimport d\n"
    theirs = "import d\nimport e\n"
    repo = _merge(
        make_git_repo,
        "myers",
        {"src/pkg/mod.py": (base, ours, theirs)},
        config={"diff.algorithm": "myers"},
    )
    block = (["import d"], ["import e"])
    assert _blocks(repo, "src/pkg/mod.py") == [block]
    assert _mod.classify_block("src/pkg/mod.py", *block) == "import_union"
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/mod.py"]),
        [repo / "src/pkg/mod.py"],
        [(None, _UNVERIFIABLE, _PROJECTION_MISMATCH)],
    )


# ---------------------------------------------------------------------------
# Lines git keeps once, outside the working block (#3930)
# ---------------------------------------------------------------------------

_DOC_BASE = "# Runbook\n\nintro\n"
_PY_BASE = "def f():\n    return 1\n"


def _verified_section(title: str) -> str:
    step = f"step {title.lower()}"
    return f"{_DOC_BASE}\n## {title}\n\n{step}\n\nThen verify with doctor.\n"


def _guarded_import(module: str) -> str:
    guard = f"try:\n    import {module} as json\nexcept ImportError:\n"
    return f"{guard}    json = None\n\n\n{_PY_BASE}"


def _paren_import(module: str) -> str:
    return f"from {module} import (\n    Thing,\n)\n\n\n{_PY_BASE}"


def _shared_middle_section(first: str, last: str) -> str:
    middle = "needs sudo\nset FOO=1\ncheck logs\nretry once"
    return f"{_DOC_BASE}\n{first}\n{middle}\n{last}\n"


@pytest.mark.parametrize(
    ("path", "base", "ours", "theirs", "blocks"),
    [
        pytest.param(
            "src/pkg/mod.py",
            _PY_BASE,
            _paren_import("alpha"),
            _paren_import("beta"),
            [(["from alpha import ("], ["from beta import ("])],
            id="A-parenthesized-import",
        ),
        pytest.param(
            "docs/runbook.md",
            _DOC_BASE,
            _verified_section("A"),
            _verified_section("B"),
            [(["## A", "", "step a"], ["## B", "", "step b"])],
            id="B-shared-closing-sentence",
        ),
        pytest.param(
            "docs/runbook.md",
            _DOC_BASE,
            f"{_DOC_BASE}\n```bash\ncmd-a --force\n```\n",
            f"{_DOC_BASE}\n```bash\ncmd-b\n```\n",
            [(["cmd-a --force"], ["cmd-b"])],
            id="C-shared-code-fence",
        ),
        pytest.param(
            "src/pkg/mod.py",
            _PY_BASE,
            _guarded_import("ujson"),
            _guarded_import("orjson"),
            [(["    import ujson as json"], ["    import orjson as json"])],
            id="D-shared-try-guard",
        ),
        pytest.param(
            "docs/runbook.md",
            _DOC_BASE,
            _shared_middle_section("## Restart", "then restart"),
            _shared_middle_section("## Rollback", "then roll back"),
            [
                (["## Restart"], ["## Rollback"]),
                (["then restart"], ["then roll back"]),
            ],
            id="E-one-hunk-split-in-two-blocks",
        ),
    ],
)
def test_a_block_that_is_only_part_of_its_hunk_is_refused(
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    base: str,
    ours: str,
    theirs: str,
    blocks: list[tuple[list[str], list[str]]],
) -> None:
    """Git keeps lines both sides added once, outside the block: refuse it."""
    repo = _merge(make_git_repo, "part-of-hunk", {path: (base, ours, theirs)})
    assert _blocks(repo, path) == blocks
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, [path]),
        [repo / path],
        [
            (ordinal, _SHARED_OUTSIDE, _SHARED_OUTSIDE_DETAIL)
            for ordinal in range(1, len(blocks) + 1)
        ],
    )


def test_known_limit_a_shared_line_beyond_base_lines_is_not_judged(
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Known limit, pinned: this resolves into unbalanced markup.

    Both sides wrap the same base lines in a code fence. Git adds the shared
    closing fence once, and merge-base lines separate it from the conflict
    block, so it is outside the block's diff3 hunk and is never judged.
    """
    steps = "step 1\nstep 2\nstep 3\nstep 4\nstep 5\n"
    base = f"intro\n{steps}outro\n"
    ours = f"intro\n```bash\n{steps}```\noutro\n"
    theirs = f"intro\n```text\n{steps}```\noutro\n"
    repo = _merge(make_git_repo, "split-wrap", {"docs/r.md": (base, ours, theirs)})
    assert _blocks(repo, "docs/r.md") == [(["```bash"], ["```text"])]

    code, out = _resolve(monkeypatch, repo, ["docs/r.md"])

    assert code == 0, out
    assert json.loads(out)["categories"] == {"doc_append": 1}
    resolved = (repo / "docs/r.md").read_text(encoding="utf-8")
    assert resolved == f"intro\n```bash\n```text\n{steps}```\noutro\n"


# ---------------------------------------------------------------------------
# Refuse-and-park
# ---------------------------------------------------------------------------


def test_overlapping_logic_conflict_is_unsafe(tmp_path: Path) -> None:
    content = "def f() -> int:\n" + _conflict(["    value = 1"], ["    value = 2"])
    target = _literal(tmp_path, "src/pkg/mod.py", content)
    _assert_refused(
        lambda: _run_literal(tmp_path, [target]),
        [target],
        [(1, _UNSAFE_SHAPE, _NO_DETAIL)],
    )


def test_doc_category_gated_by_path_not_content_shape(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CHANGELOG-shaped disjoint append in a source file must still refuse."""
    repo = _merge(
        make_git_repo,
        "path-gated",
        {
            "src/pkg/mod.py": (
                "# Changelog\n",
                "# Changelog\n\n## Added\n- ours\n",
                "# Changelog\n\n## Fixed\n- theirs\n",
            )
        },
    )
    assert _blocks(repo, "src/pkg/mod.py") == [
        (["## Added", "- ours"], ["## Fixed", "- theirs"])
    ]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/mod.py"]),
        [repo / "src/pkg/mod.py"],
        [(1, _UNSAFE_SHAPE, _NO_DETAIL)],
    )


def test_changelog_named_source_module_refused_not_doc_appended(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4057: two competing insertions into a changelog*.py module with an
    empty merge-base span must refuse as unsafe, not concatenate as doc_append."""
    target = "src/cw/reconcile/review_recipes/changelog_repair.py"
    repo = _merge(
        make_git_repo,
        "changelog-source",
        {target: ("X = 0\n", "X = 0\nOURS = 1\n", "X = 0\nTHEIRS = 2\n")},
    )
    assert _blocks(repo, target) == [(["OURS = 1"], ["THEIRS = 2"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, [target]),
        [repo / target],
        [(1, _UNSAFE_SHAPE, _NO_DETAIL)],
    )


def test_atomicity_one_unsafe_file_blocks_all_writes(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_base = "# Changelog\n"
    doc_ours = "# Changelog\n\n## Added\n- ours\n"
    doc_theirs = "# Changelog\n\n## Fixed\n- theirs\n"
    repo = _merge(
        make_git_repo,
        "atomic",
        {
            "CHANGELOG.md": (doc_base, doc_ours, doc_theirs),
            "src/pkg/mod.py": (
                "def f() -> int:\n    return 0\n",
                "def f() -> int:\n    return 1\n",
                "def f() -> int:\n    return 2\n",
            ),
        },
    )
    assert _blocks(repo, "CHANGELOG.md") == [
        (["## Added", "- ours"], ["## Fixed", "- theirs"])
    ]
    assert _blocks(repo, "src/pkg/mod.py") == [(["    return 1"], ["    return 2"])]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["CHANGELOG.md", "src/pkg/mod.py"]),
        [repo / "CHANGELOG.md", repo / "src/pkg/mod.py"],
        [(1, _UNSAFE_SHAPE, _NO_DETAIL)],
    )


def test_no_conflict_markers_is_unsafe(tmp_path: Path) -> None:
    """A listed file with no markers (delete/modify, binary) is not resolvable."""
    target = _literal(tmp_path, "CHANGELOG.md", "# Changelog\n\nno markers here\n")
    _assert_refused(
        lambda: _run_literal(tmp_path, [target]),
        [target],
        [(None, "no_conflict_markers", _NO_DETAIL)],
    )


def test_malformed_conflict_markers_treated_as_unsafe(tmp_path: Path) -> None:
    truncated = "# Changelog\n<<<<<<< HEAD\nours\n=======\ntheirs\n"
    target = _literal(tmp_path, "CHANGELOG.md", truncated)
    detail = "unterminated conflict block: missing '>>>>>>>'"
    _assert_refused(
        lambda: _run_literal(tmp_path, [target]),
        [target],
        [(None, "malformed_conflict_markers", detail)],
    )


def test_diff3_base_marker_treated_as_unsafe(tmp_path: Path) -> None:
    diff3 = (
        "# Changelog\n"
        "<<<<<<< HEAD\nours\n||||||| base\nbase\n=======\ntheirs\n>>>>>>> origin/main\n"
    )
    target = _literal(tmp_path, "CHANGELOG.md", diff3)
    detail = "unexpected marker at line 4: '||||||| base'"
    _assert_refused(
        lambda: _run_literal(tmp_path, [target]),
        [target],
        [(None, "malformed_conflict_markers", detail)],
    )


def test_nested_open_marker_treated_as_unsafe(tmp_path: Path) -> None:
    nested = "<<<<<<< HEAD\nours\n<<<<<<< HEAD\n=======\ntheirs\n>>>>>>> origin/main\n"
    target = _literal(tmp_path, "CHANGELOG.md", nested)
    detail = "unexpected marker at line 3: '<<<<<<< HEAD'"
    _assert_refused(
        lambda: _run_literal(tmp_path, [target]),
        [target],
        [(None, "malformed_conflict_markers", detail)],
    )


def test_stray_close_marker_treated_as_unsafe(tmp_path: Path) -> None:
    stray = "# Changelog\n>>>>>>> origin/main\n"
    target = _literal(tmp_path, "CHANGELOG.md", stray)
    detail = "stray marker at line 2: '>>>>>>> origin/main'"
    _assert_refused(
        lambda: _run_literal(tmp_path, [target]),
        [target],
        [(None, "malformed_conflict_markers", detail)],
    )


def test_unreadable_conflicted_files_list_exits_2_no_writes(tmp_path: Path) -> None:
    missing = tmp_path / "nope.txt"
    code = _mod.main(["resolve", "--conflicted-files", str(missing), "--json"])
    assert code == 2


def test_empty_conflicted_files_list_exits_2(tmp_path: Path) -> None:
    listing = tmp_path / "empty.txt"
    listing.write_text("\n  \n", encoding="utf-8")
    code = _mod.main(["resolve", "--conflicted-files", str(listing), "--json"])
    assert code == 2


def test_unreadable_conflicted_file_exits_2_no_writes(tmp_path: Path) -> None:
    doc = _literal(tmp_path, "CHANGELOG.md", _conflict(["## A"], ["## B"]))
    missing = tmp_path / "src" / "gone.py"
    code, _ = _run_literal(tmp_path, [doc, missing])
    assert code == 2
    assert "<<<<<<<" in doc.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Blank-side refusal (no git needed, #3930)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["ours", "theirs"])
def test_delete_versus_modify_is_refused_and_writes_nothing(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    base = "def run():\n    step(force=False)\n    done()\n"
    deleting = "def run():\n    done()\n"
    modifying = "def run():\n    step(force=True)\n    done()\n"
    ours, theirs = (deleting, modifying) if side == "ours" else (modifying, deleting)
    repo = _merge(
        make_git_repo, f"clash-{side}", {"src/pkg/clash.py": (base, ours, theirs)}
    )
    kept = "    step(force=True)"
    expected = ([], [kept]) if side == "ours" else ([kept], [])
    assert _blocks(repo, "src/pkg/clash.py") == [expected]
    entries = _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/clash.py"]),
        [repo / "src/pkg/clash.py"],
        [(1, _BLANK_SIDE, _NO_DETAIL)],
    )
    heads = ("", kept) if side == "ours" else (kept, "")
    assert (entries[0]["ours_head"], entries[0]["theirs_head"]) == heads


@pytest.mark.parametrize("side", ["ours", "theirs"])
@pytest.mark.parametrize(
    "content",
    [
        ("alpha\nomega\n", "beta", "gamma"),
        ("import alpha\nimport omega\n", "import beta", "import gamma"),
    ],
    ids=["source", "import"],
)
def test_a_superset_insert_is_refused_as_a_blank_side_block(
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    side: str,
    content: tuple[str, str, str],
) -> None:
    base, first, second = content
    lines = base.splitlines(keepends=True)
    inserted_once = lines[0] + first + "\n" + lines[1]
    inserted_twice = lines[0] + first + "\n" + second + "\n" + lines[1]
    ours, theirs = (
        (inserted_once, inserted_twice)
        if side == "ours"
        else (inserted_twice, inserted_once)
    )
    path = "src/pkg/superset.py"
    repo = _merge(
        make_git_repo, f"superset-{side}-{content[1][:3]}", {path: (base, ours, theirs)}
    )
    expected = ([], [second]) if side == "ours" else ([second], [])
    assert _blocks(repo, path) == [expected]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, [path]),
        [repo / path],
        [(1, _BLANK_SIDE, _NO_DETAIL)],
    )


@pytest.mark.parametrize("side", ["ours", "theirs"])
def test_a_blank_side_block_in_a_docs_file_is_refused(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    base = "intro\nkeep this note\nfoot\n"
    deleting = "intro\nfoot\n"
    editing = "intro\nkeep this note, edited\nfoot\n"
    ours, theirs = (deleting, editing) if side == "ours" else (editing, deleting)
    repo = _merge(
        make_git_repo, f"docs-blank-{side}", {"docs/notes.md": (base, ours, theirs)}
    )
    kept = ["keep this note, edited"]
    expected = ([], kept) if side == "ours" else (kept, [])
    assert _blocks(repo, "docs/notes.md") == [expected]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["docs/notes.md"]),
        [repo / "docs/notes.md"],
        [(1, _BLANK_SIDE, _NO_DETAIL)],
    )


def test_a_blank_side_block_refuses_the_whole_file(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    base = "import os\na = 1\nb = 2\nc = 3\nd = 4\nkill = 7\n"
    ours = "import os\nimport re\na = 1\nb = 2\nc = 3\nd = 4\n"
    theirs = "import os\nimport sys\na = 1\nb = 2\nc = 3\nd = 4\nkill = 8\n"
    repo = _merge(make_git_repo, "mixed", {"src/pkg/mix.py": (base, ours, theirs)})
    assert _blocks(repo, "src/pkg/mix.py") == [
        (["import re"], ["import sys"]),
        ([], ["kill = 8"]),
    ]
    _assert_refused(
        lambda: _resolve(monkeypatch, repo, ["src/pkg/mix.py"]),
        [repo / "src/pkg/mix.py"],
        [(2, _BLANK_SIDE, _NO_DETAIL)],
    )


@pytest.mark.parametrize("side", ["ours", "theirs"])
def test_git_merges_a_truly_one_sided_insert_cleanly(
    make_git_repo: Callable[..., Path], side: str
) -> None:
    """The sample behind removing the one_sided_insert category: git merges it."""
    base = "alpha\nomega\nzeta\n"
    editing = "alpha\nomega\nzeta2\n"
    inserting = "alpha\nbeta\nomega\nzeta\n"
    ours, theirs = (inserting, editing) if side == "ours" else (editing, inserting)
    repo = _merge(
        make_git_repo,
        f"clean-insert-{side}",
        {"src/pkg/clean.py": (base, ours, theirs)},
        expect_conflict=False,
    )
    text = (repo / "src/pkg/clean.py").read_text(encoding="utf-8")
    assert "beta" in text
    assert _blocks(repo, "src/pkg/clean.py") == []
    assert "<<<<<<<" not in text


# ---------------------------------------------------------------------------
# Unit-level classification
# ---------------------------------------------------------------------------


def test_classify_block_categories() -> None:
    assert _mod.classify_block("CHANGELOG.md", [], ["x"]) == "unsafe"
    assert _mod.classify_block("CHANGELOG.md", ["x"], ["  ", ""]) == "unsafe"
    assert _mod.classify_block("CHANGELOG.md", [], []) == "unsafe"
    assert _mod.classify_block("a.py", ["import os"], []) == "unsafe"
    assert _mod.classify_block("docs/a.md", ["a"], ["  "]) == "unsafe"
    assert _mod.classify_block("a.py", ["import os"], ["import sys"]) == "import_union"
    assert _mod.classify_block("docs/a.txt", ["a"], ["b"]) == "doc_append"
    assert _mod.classify_block("a.py", ["a = 1"], ["a = 2"]) == "unsafe"


def test_is_doc_path_allowlist() -> None:
    assert _mod.is_doc_path("CHANGELOG.md")
    assert _mod.is_doc_path("CHANGELOG")
    assert _mod.is_doc_path("docs/guide/thing.txt")
    assert not _mod.is_doc_path("src/cw/cli.py")


@pytest.mark.parametrize(
    "path",
    [
        "src/cw/reconcile/review_recipes/changelog_repair.py",
        "src/cw/changelog_sync.py",
        ".github/workflows/changelog-gate.yml",
        "CHANGELOG.py",
        "CHANGELOG.md.orig",
    ],
)
def test_is_doc_path_rejects_changelog_named_source(path: str) -> None:
    """#4057: a changelog* name qualifies only with a doc suffix."""
    assert not _mod.is_doc_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "CHANGELOG.md",
        "CHANGELOG",
        "changelog.rst",
        "ChangeLog.TXT",
        "CHANGELOG-notes.md",
        "CHANGELOG-2025.md",
        "pkg/sub/CHANGELOG.md",
        "docs/changelog_helper.py",
    ],
)
def test_is_doc_path_accepts_changelog_documentation(path: str) -> None:
    assert _mod.is_doc_path(path)


def test_is_doc_path_excludes_non_docs_markdown() -> None:
    """A bare .md suffix outside docs/ is NOT doc-safe -- this repo's own
    orchestration prose lives exactly there, and the binding operator
    directive scopes doc_append to 'the docs/CHANGELOG allowlist' only."""
    assert not _mod.is_doc_path("README.md")
    assert not _mod.is_doc_path(".claude/commands/auto-dev-finalize.md")
    assert not _mod.is_doc_path(".claude/skills/some-skill/SKILL.md")
    assert not _mod.is_doc_path("CLAUDE.md")


def test_is_doc_path_docs_check_is_root_anchored() -> None:
    """`docs` must be the FIRST path component, not merely present anywhere."""
    assert not _mod.is_doc_path(".claude/docs/coding/output-formats.md")
    assert not _mod.is_doc_path("src/pkg/docs/notes.md")
    assert not _mod.is_doc_path("a/b/docs/c/d.md")
    assert _mod.is_doc_path("docs/a.md")
    assert _mod.is_doc_path("docs/guide/nested/thing.md")


def test_import_union_recognizes_non_python_import_forms() -> None:
    ours = ["import type { A } from 'a';"]
    theirs = ["import { B } from 'b';"]
    assert _mod.classify_block("web/app.ts", ours, theirs) == "import_union"


def test_blank_lines_do_not_defeat_import_union() -> None:
    ours = ["import os", ""]
    theirs = ["", "import sys"]
    assert _mod.classify_block("a.py", ours, theirs) == "import_union"


def test_diff3_render_parses_forty_character_markers() -> None:
    render = (
        "top\n"
        + "<" * 40
        + " ours\nA\n"
        + "|" * 40
        + " base\nB\n"
        + "=" * 40
        + "\nC\n"
        + ">" * 40
        + " theirs\nend\n"
    )
    segments = _mod.parse_segments(render, marker_size=40, diff3=True)
    block = segments[1]
    assert isinstance(block, _mod.ConflictBlock)
    assert block.ours == ["A"]
    assert block.base == ["B"]
    assert block.theirs == ["C"]


# ---------------------------------------------------------------------------
# CLI contract
# ---------------------------------------------------------------------------


def _run_cli(
    listing: Path, *, cwd: Path, json_flag: bool = True
) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, str(_SCRIPT), "resolve", "--conflicted-files", str(listing)]
    if json_flag:
        argv.append("--json")
    return subprocess.run(
        argv, capture_output=True, text=True, check=False, cwd=cwd, env=dict(os.environ)
    )


def test_cli_exit_code_and_json_contract(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    repo = _merge(
        make_git_repo,
        "cli-contract",
        {
            "CHANGELOG.md": (
                "# Changelog\n",
                "# Changelog\n\n## Added\n- ours\n",
                "# Changelog\n\n## Fixed\n- theirs\n",
            ),
            "src/pkg/bad.py": (
                "x = 0\n",
                "x = 1\n",
                "x = 2\n",
            ),
        },
    )
    assert _blocks(repo, "CHANGELOG.md") == [
        (["## Added", "- ours"], ["## Fixed", "- theirs"])
    ]
    assert _blocks(repo, "src/pkg/bad.py") == [(["x = 1"], ["x = 2"])]
    ok = _run_cli(_listing_in(tmp_path, ["CHANGELOG.md"]), cwd=repo)
    assert ok.returncode == 0, ok.stderr
    payload = json.loads(ok.stdout)
    assert payload["safe"] is True
    assert payload["resolved_files"] == ["CHANGELOG.md"]
    assert payload["categories"]["doc_append"] == 1

    def run_refused() -> tuple[int, str]:
        refused = _run_cli(_listing_in(tmp_path, ["src/pkg/bad.py"]), cwd=repo)
        assert json.loads(refused.stdout)["files"][0]["path"] == "src/pkg/bad.py"
        return refused.returncode, refused.stdout

    _assert_refused(
        run_refused, [repo / "src/pkg/bad.py"], [(1, _UNSAFE_SHAPE, _NO_DETAIL)]
    )

    usage = _run_cli(tmp_path / "absent.txt", cwd=repo)
    assert usage.returncode == 2
    assert usage.stdout.strip() == ""
    assert "classify_merge_conflict" in usage.stderr


def _listing_in(tmp_path: Path, rels: list[str]) -> Path:
    listing = tmp_path / f"listing-{'-'.join(r.replace('/', '_') for r in rels)}.txt"
    listing.write_text("\n".join(rels) + "\n", encoding="utf-8")
    return listing


def test_cli_human_summary_without_json_flag(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    repo = _merge(
        make_git_repo,
        "cli-human",
        {
            "CHANGELOG.md": (
                "# Changelog\n",
                "# Changelog\n\n## Added\n- ours\n",
                "# Changelog\n\n## Fixed\n- theirs\n",
            )
        },
    )
    assert _blocks(repo, "CHANGELOG.md") == [
        (["## Added", "- ours"], ["## Fixed", "- theirs"])
    ]
    result = _run_cli(
        _listing_in(tmp_path, ["CHANGELOG.md"]), cwd=repo, json_flag=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("classify_merge_conflict: resolved")
    assert "doc_append" in result.stdout


def test_cli_human_summary_on_refusal(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> None:
    repo = _merge(
        make_git_repo,
        "cli-refusal",
        {"src/pkg/bad.py": ("x = 0\n", "x = 1\n", "x = 2\n")},
    )
    assert _blocks(repo, "src/pkg/bad.py") == [(["x = 1"], ["x = 2"])]
    before = (repo / "src/pkg/bad.py").read_bytes()
    result = _run_cli(
        _listing_in(tmp_path, ["src/pkg/bad.py"]), cwd=repo, json_flag=False
    )
    assert result.returncode == 1
    assert result.stdout.startswith("classify_merge_conflict: refused")
    assert (repo / "src/pkg/bad.py").read_bytes() == before


def test_classify_merge_conflict_declares_cw_script_version_header() -> None:
    """Line 2 (index 1) carries the marker the #2141 resolvers grep for."""
    lines = _SCRIPT.read_text(encoding="utf-8").splitlines()
    assert lines[1] == "# cw-script-version: 3"


def test_a_block_matching_no_single_diff3_hunk_is_unverifiable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Projections agree, yet the working block sits inside no one diff3 hunk.

    Git's own alignment may split a working block across hunks; the block must
    then refuse, not be matched by its first or last hunk. The stages and the
    render are stubbed at their seams: the projection check is what is under test.
    """
    working = "<<<<<<< HEAD\nx\ny\n=======\nx\np\n>>>>>>> origin/main\n"
    render = (
        "x\n"
        + "<" * 40
        + " ours\ny\n"
        + "|" * 40
        + " base\n"
        + "=" * 40
        + "\np\n"
        + ">" * 40
        + " theirs\n"
    )
    monkeypatch.setattr(
        _mod, "_stage_blobs", lambda _target: {1: "a" * 40, 2: "b" * 40, 3: "c" * 40}
    )
    monkeypatch.setattr(_mod, "_render_diff3", lambda _target, _stages: render)
    verdict = _mod.classify_file("docs/split.md", working, tmp_path / "docs/split.md")
    assert verdict.safe is False
    assert verdict.unsafe_blocks == [
        {
            "block": 1,
            "reason": "merge_base_unverifiable",
            "ours_head": "x",
            "theirs_head": "x",
            "detail": "block does not match exactly one diff3 hunk",
        }
    ]
