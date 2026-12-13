"""A ruff-based fixture repo for the autofix-only proof (#3729).

The one home of the ruff fixture builder shared by ``test_autofix_only.py``,
``test_autofix_commands.py``, ``test_cli_review_converge_delta.py``,
``test_cli_review_converge.py`` and ``test_codex_fix_loop_commit.py``. Ruff runs
as ``[sys.executable, "-m", "ruff"]`` (importable in the test venv); ``uv`` is a
guarded tool and is never launched for real. No fixtures, so this module needs
no ``pytest_plugins`` registration.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from typing import TYPE_CHECKING, NamedTuple

from tests._shared.git_repos import add_bare_origin, git_in
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

#: The ruff launcher the tests inject in place of the ``uv``-built binary.
RUFF_ARGV: tuple[str, ...] = (sys.executable, "-m", "ruff")
#: The default branch's tool config: import sorting on, double quotes.
RUFF_PYPROJECT = (
    '[project]\nname = "autofix-fixture"\nversion = "0"\n\n'
    '[tool.ruff.lint]\nselect = ["I"]\n'
)
#: A branch-authored config that formats differently (single quotes).
SINGLE_QUOTE_PYPROJECT = (
    RUFF_PYPROJECT + '\n[tool.ruff.format]\nquote-style = "single"\n'
)
#: The reviewed source: unsorted imports and unformatted code.
UNSORTED_SOURCE = "import sys\nimport os\n\nVALUE = 'a'+os.sep+sys.platform\n"
#: :data:`UNSORTED_SOURCE` after ``ruff check --fix`` then ``ruff format`` under
#: :data:`RUFF_PYPROJECT` (verified with ruff 0.15.14).
AUTOFIXED_SOURCE = 'import os\nimport sys\n\nVALUE = "a" + os.sep + sys.platform\n'
#: The source file the fixture branch adds at the clean sha.
SOURCE_PATH = "mod.py"
_PREP_PR_STATE = ".claude/scripts/prep_pr_state.py"
#: The detector and the sibling modules it imports: a tree needs all of them.
_DETECTOR_FILES: tuple[str, ...] = (
    _PREP_PR_STATE,
    ".claude/scripts/gate_slot.py",
    ".claude/scripts/gate_key.py",
)


class AutofixRepo(NamedTuple):
    """A feature branch at its clean sha over a ruff-configured default branch."""

    repo: Path
    origin: Path
    clean_sha: str
    default_branch: str


def _ruff(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*RUFF_ARGV, *args, "--no-cache"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def ruff_autofix(repo: Path) -> None:
    """``ruff check --fix .`` then ``ruff format .`` in *repo*."""
    _ruff(repo, "check", "--fix", ".")
    formatted = _ruff(repo, "format", ".")
    assert formatted.returncode == 0, formatted.stderr


def ruff_is_clean(repo: Path) -> bool:
    """Whether ``ruff check .`` and ``ruff format --check .`` both pass in *repo*."""
    return (
        _ruff(repo, "check", ".").returncode == 0
        and _ruff(repo, "format", "--check", ".").returncode == 0
    )


def _commit_all_tracked(repo: Path, message: str) -> str:
    git_in(repo, "add", "-u")
    git_in(repo, "commit", "-m", message)
    return git_in(repo, "rev-parse", "HEAD")


def write_file(repo: Path, relpath: str, content: str) -> None:
    path = repo / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def build_autofix_repo(
    make_git_repo: Callable[..., Path],
    name: str,
    *,
    branch_pyproject: str | None = None,
) -> AutofixRepo:
    """``main`` carries the ruff config and the real ``prep_pr_state.py``; pushed.

    ``feature`` then adds :data:`UNSORTED_SOURCE` (and *branch_pyproject*, a
    branch-authored ``pyproject.toml``, when given) and is pushed: that commit
    is the clean sha.
    """
    repo = make_git_repo(name)
    write_file(repo, "pyproject.toml", RUFF_PYPROJECT)
    (repo / _PREP_PR_STATE).parent.mkdir(parents=True, exist_ok=True)
    for relpath in _DETECTOR_FILES:
        shutil.copyfile(_REPO_ROOT / relpath, repo / relpath)
    git_in(repo, "add", "pyproject.toml", *_DETECTOR_FILES)
    git_in(repo, "commit", "-m", "ruff config and detector")
    git_in(repo, "checkout", "-b", "feature")
    write_file(repo, SOURCE_PATH, UNSORTED_SOURCE)
    git_in(repo, "add", SOURCE_PATH)
    if branch_pyproject is not None:
        write_file(repo, "pyproject.toml", branch_pyproject)
        git_in(repo, "add", "pyproject.toml")
    git_in(repo, "commit", "-m", "unformatted source")
    origin = add_bare_origin(repo)
    return AutofixRepo(repo, origin, git_in(repo, "rev-parse", "HEAD"), "main")


def commit_autofix_output(repo: Path, *, config: str | None = None) -> str:
    """Run the ruff autofix pair in *repo*, commit every tracked change, return HEAD.

    *config* is a ``pyproject.toml`` to format under instead of the branch's
    own; the branch's file is put back before the commit.
    """
    pyproject = repo / "pyproject.toml"
    saved = pyproject.read_text(encoding="utf-8") if config is not None else None
    if config is not None:
        pyproject.write_text(config, encoding="utf-8")
    ruff_autofix(repo)
    if saved is not None:
        pyproject.write_text(saved, encoding="utf-8")
    return _commit_all_tracked(repo, "autofix")


def commit_edit(repo: Path, relpath: str, content: str) -> str:
    """Write *content* at *relpath*, commit it, return HEAD."""
    write_file(repo, relpath, content)
    git_in(repo, "add", relpath)
    git_in(repo, "commit", "-m", f"edit {relpath}")
    return git_in(repo, "rev-parse", "HEAD")


def commit_on_default(repo: Path, relpath: str, content: str) -> str:
    """Commit *relpath* on ``main``, push it, return to ``feature``; the new sha."""
    git_in(repo, "checkout", "main")
    sha = commit_edit(repo, relpath, content)
    git_in(repo, "push", "origin", "main")
    git_in(repo, "fetch", "origin")
    git_in(repo, "checkout", "feature")
    return sha


def seed_default_branch(repo: Path) -> None:
    """Give a pushed repo's ``main`` the ruff config and the real detector.

    *repo* is on ``feature`` with an ``origin``; it ends back on ``feature``.
    """
    commit_on_default(repo, "pyproject.toml", RUFF_PYPROJECT)
    for relpath in _DETECTOR_FILES:
        source = (_REPO_ROOT / relpath).read_text(encoding="utf-8")
        commit_on_default(repo, relpath, source)


def remove_on_default(repo: Path, relpath: str) -> str:
    """Delete *relpath* on ``main``, push it, return to ``feature``; the new sha."""
    git_in(repo, "checkout", "main")
    git_in(repo, "rm", "-q", relpath)
    git_in(repo, "commit", "-m", f"remove {relpath}")
    sha = git_in(repo, "rev-parse", "HEAD")
    git_in(repo, "push", "origin", "main")
    git_in(repo, "fetch", "origin")
    git_in(repo, "checkout", "feature")
    return sha


def gate_config_text(autofix: Mapping[str, str]) -> str:
    """A ``.claude/project-config.yaml`` holding only ``quality_gates.autofix``."""
    lines = ["quality_gates:", "  autofix:"]
    lines.extend(f"    {name}: {command!r}" for name, command in autofix.items())
    return "\n".join(lines) + "\n"
