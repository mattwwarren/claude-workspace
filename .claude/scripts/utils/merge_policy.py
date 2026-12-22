"""The ``project-config.yaml`` copies a branch cannot edit (ADR-0026).

``prep_pr_finalize.py`` reads ``pr.auto_merge`` from three places: the worktree it
is aimed at, the main checkout, and the PR's base ref on ``origin``. This module
reads the last two and keeps "there is no such file" apart from "it could not be
read", because the first contributes nothing and the second refuses.

Stdlib only, and it must not import ``cw``: the script runs under the shebang
interpreter. Every subprocess goes through the caller's bounded runner; a runner
that raises (timeout, launch failure, undecodable output) is an ``ERROR`` source.
"""

from __future__ import annotations

import posixpath
import subprocess
from pathlib import Path
from typing import Final, NamedTuple, Protocol

CONFIG_DIR: Final = ".claude"
CONFIG_NAME: Final = "project-config.yaml"
CONFIG_RELPATH: Final = f"{CONFIG_DIR}/{CONFIG_NAME}"

#: The source does not exist for this repository (no main checkout).
NOT_APPLICABLE: Final = "not_applicable"
#: The source exists and carries no config file.
ABSENT: Final = "absent"
#: The config file was read; ``detail`` is its text.
TEXT: Final = "text"
#: The source could not be read; ``detail`` is the one-line cause.
ERROR: Final = "error"

_LINK_MODE: Final = "120000"
_FILE_MODES: Final = frozenset({"100644", "100755"})


class Runner(Protocol):
    """The script's bounded subprocess runner."""

    def __call__(
        self, cmd: list[str], *, cwd: Path
    ) -> subprocess.CompletedProcess[str]: ...


class ConfigSource(NamedTuple):
    """One read of a config copy: its state, a name for messages, and the detail."""

    state: str
    label: str
    detail: str = ""


class _UnreadableError(Exception):
    """A git read that failed or cannot be followed; the message is the cause."""


class _TreeEntry(NamedTuple):
    mode: str
    sha: str


def _git(repo: Path, run: Runner, what: str, *args: str) -> str:
    """Stdout of ``git <args>`` in *repo*; raises :class:`_UnreadableError`."""
    try:
        done = run(["git", *args], cwd=repo)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        msg = f"{what} could not be read: {type(exc).__name__}"
        raise _UnreadableError(msg) from exc
    if done.returncode != 0:
        lines = done.stderr.strip().splitlines()
        cause = lines[0] if lines else f"git exited {done.returncode}"
        msg = f"{what} could not be read: {cause}"
        raise _UnreadableError(msg)
    return done.stdout


def has_origin(repo: Path, run: Runner) -> tuple[bool, str]:
    """``(whether *repo* has an origin remote, "")``, or ``(False, error)``."""
    try:
        remotes = _git(repo, run, f"the git remotes of {repo}", "remote")
    except _UnreadableError as exc:
        return False, f"{exc}"
    return "origin" in remotes.split(), ""


def main_checkout_config(repo: Path, run: Runner) -> ConfigSource:
    """The main checkout's working copy, committed or not.

    The main checkout is the parent of the common git dir, and only when that dir
    is named ``.git``: a bare repository, a submodule and a separate git dir have
    no checkout beside it.
    """
    label = f"the main checkout of {repo}"
    try:
        out = _git(
            repo,
            run,
            f"the git common dir of {repo}",
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        )
    except _UnreadableError as exc:
        return ConfigSource(ERROR, label, f"{exc}")
    common = Path(out.strip())
    if common.name != ".git":
        return ConfigSource(NOT_APPLICABLE, label)
    path = common.parent / CONFIG_DIR / CONFIG_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return ConfigSource(ABSENT, str(path))
    except (OSError, ValueError) as exc:
        return ConfigSource(ERROR, str(path), f"cannot read {path}: {exc}")
    return ConfigSource(TEXT, str(path), text)


def base_ref_config(repo: Path, base: str, run: Runner) -> ConfigSource:
    """The copy committed on ``origin/<base>``, after a bounded fetch of that branch.

    A failed fetch falls back to the existing tracking ref; with no such ref the
    base cannot be resolved, which is an ``ERROR``.
    """
    ref = f"refs/remotes/origin/{base}"
    label = f"origin/{base}:{CONFIG_RELPATH}"
    try:
        _fetch(repo, base, ref, run)
        commit = _git(
            repo, run, f"origin/{base}", "rev-parse", "--verify", f"{ref}^{{commit}}"
        ).strip()
        text = _committed_text(repo, commit, label, run)
    except _UnreadableError as exc:
        return ConfigSource(ERROR, label, f"{exc}")
    if text is None:
        return ConfigSource(ABSENT, label)
    return ConfigSource(TEXT, label, text)


def _fetch(repo: Path, base: str, ref: str, run: Runner) -> None:
    refspec = f"+refs/heads/{base}:{ref}"
    try:
        _git(repo, run, "origin", "fetch", "--no-tags", "origin", refspec)
    except _UnreadableError:
        # Offline or a deleted branch: the tracking ref answers, or its absence does.
        return


def _committed_text(repo: Path, commit: str, label: str, run: Runner) -> str | None:
    """The config text in *commit*'s tree, or None when there is no such file.

    One committed symlink is followed inside the tree, whether it is the file or
    its directory. Any other non-file is unreadable.
    """

    def entry(path: str) -> _TreeEntry | None:
        out = _git(repo, run, label, "ls-tree", "--full-tree", commit, "--", path)
        if not out:
            return None
        mode, _kind, sha = out.split("\t", 1)[0].split()
        return _TreeEntry(mode, sha)

    def blob(found: _TreeEntry) -> str:
        return _git(repo, run, label, "cat-file", "blob", found.sha)

    found = entry(CONFIG_RELPATH)
    if found is None:
        directory = entry(CONFIG_DIR)
        if directory is None or directory.mode != _LINK_MODE:
            return None
        found = entry(f"{_hop('', blob(directory), label)}/{CONFIG_NAME}")
        if found is None:
            return None
    elif found.mode == _LINK_MODE:
        found = entry(_hop(CONFIG_DIR, blob(found), label))
    if found is None or found.mode not in _FILE_MODES:
        msg = f"{label} is not a readable file"
        raise _UnreadableError(msg)
    return blob(found)


def _hop(directory: str, target: str, label: str) -> str:
    """The in-tree path a symlink in *directory* names; raises if it leaves the tree."""
    path = posixpath.normpath(posixpath.join(directory, target))
    if path.startswith(("/", "..")):
        msg = f"{label} is a symlink that leaves the repository"
        raise _UnreadableError(msg)
    return path
