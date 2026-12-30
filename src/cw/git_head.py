"""A worktree's checked-out branch and HEAD sha, read from files (#4230).

The stage-advance gates ask both questions while ``sessions_lock`` may be held,
where ADR-0019 forbids a subprocess, so this module reads the git directory
instead of running ``git branch --show-current`` and ``git rev-parse HEAD``.
``cw.branch_ahead.merge_in_progress`` (#4053) is the precedent. It is a
top-level module because both ``cw.worktree`` and ``cw.branch_ahead`` need it
and the second imports the first.

Reftable repositories are the exception. Their ``HEAD`` file is a fixed stub and
the refs live in a binary table, so there each function runs the one git command
it replaces (a ticketed entry in ADR-0019's exceptions table).

**Error contract.** Any filesystem or git failure is ``None``, never a guess.
``GitTimeoutError`` is not caught; no timeout is passed, so production never
raises it. Where a file is ambiguous this is stricter than git: a branch that is
itself a symbolic ref, or a directory at the loose ref's path, has no sha.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from cw.installed_resolve import find_git_dir

if TYPE_CHECKING:
    from pathlib import Path

_REF_PREFIX: Final = "ref:"
_BRANCH_PREFIX: Final = "refs/heads/"
# What git writes to HEAD in a reftable repository, so that older readers fail.
_REFTABLE_STUB_REF: Final = "refs/heads/.invalid"
# A full SHA-1 or SHA-256 object id.
_OBJECT_ID: Final = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def read_branch(worktree: Path) -> str | None:
    """Return the branch checked out at *worktree*, or ``None``.

    An unborn branch has a name. ``None`` is a detached HEAD, a HEAD outside
    ``refs/heads/``, or an unreadable repository.
    """
    try:
        _, head = _read_head(worktree)
    except (OSError, ValueError):
        return None
    ref = _symbolic_ref(head)
    if ref == _REFTABLE_STUB_REF:
        return _git_branch(worktree)
    if ref is None or not ref.startswith(_BRANCH_PREFIX):
        return None
    return ref.removeprefix(_BRANCH_PREFIX)


def read_head_sha(worktree: Path) -> str | None:
    """Return the full commit id HEAD names at *worktree*, or ``None``.

    ``None`` is an unborn branch or an unreadable repository or ref.
    """
    try:
        git_dir, head = _read_head(worktree)
        ref = _symbolic_ref(head)
        if ref != _REFTABLE_STUB_REF:
            value = head if ref is None else _ref_value(git_dir, ref)
            return value if _OBJECT_ID.fullmatch(value) else None
    except (OSError, ValueError):
        return None
    return _git_head_sha(worktree)


def _read(path: Path) -> str:
    """*path*'s stripped text; ref names are bytes, so none fails to decode."""
    return path.read_text(encoding="utf-8", errors="surrogateescape").strip()


def _read_head(worktree: Path) -> tuple[Path, str]:
    """``(git_dir, HEAD's text)`` for *worktree*.

    Raises ``OSError`` when there is no repository or HEAD cannot be read. The
    walk up starts from the physical directory, as git's does.
    """
    git_dir = find_git_dir(worktree.resolve())
    if git_dir is None:
        msg = f"no git directory for {worktree}"
        raise FileNotFoundError(msg)
    return git_dir, _read(git_dir / "HEAD")


def _symbolic_ref(head: str) -> str | None:
    """The ref *head* names, or ``None`` when HEAD is not symbolic (detached)."""
    if not head.startswith(_REF_PREFIX):
        return None
    return head.removeprefix(_REF_PREFIX).strip()


def _ref_value(git_dir: Path, ref: str) -> str:
    """The recorded value of *ref*: the loose file, else ``packed-refs``, else ``""``.

    Only a missing loose file falls back. Any other error propagates, because
    the packed value can be older than the loose one.
    """
    common_dir = _common_dir(git_dir)
    try:
        return _read(common_dir / ref)
    except FileNotFoundError:
        packed = _read(common_dir / "packed-refs")
    for line in packed.split("\n"):
        value, _, name = line.partition(" ")
        if name == ref:
            return value
    return ""


def _common_dir(git_dir: Path) -> Path:
    """The directory holding shared refs: a linked worktree names its own."""
    try:
        return git_dir / _read(git_dir / "commondir")
    except FileNotFoundError:
        return git_dir


def _git_branch(worktree: Path) -> str | None:
    """Ask git for the branch (reftable only)."""
    # Deferred: cw.worktree's __init__ imports _paths, which imports this module.
    from cw.worktree._git import _checked_out_branch

    return _checked_out_branch(worktree)


def _git_head_sha(worktree: Path) -> str | None:
    """Ask git for HEAD's sha (reftable only)."""
    # Deferred for the same cycle as _git_branch.
    from cw.worktree._git import _run_git

    try:
        result = _run_git("rev-parse", "HEAD", cwd=worktree, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None
