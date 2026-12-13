"""Git metadata for a worktree's branch, used to build stage results.

Why a module of its own: ``git_facts`` lived in ``cw.local_runner`` (removed in
#3995) and the codex impl/finalize drivers and the stage-verification helpers
imported it from there. This leaf imports only ``cw._git`` and ``cw.worktree``.
"""

from __future__ import annotations

import contextlib
import subprocess
from typing import TYPE_CHECKING, TypedDict

from cw._git import run_git
from cw.worktree import _parse_numstat_totals

if TYPE_CHECKING:
    from pathlib import Path

# Bounds each git call ``git_facts`` makes (#2565), mirroring
# ``codex_boot._GIT_SUBPROCESS_TIMEOUT_SECONDS``: one hung git must not stall
# the caller that collects the facts.
GIT_FACTS_TIMEOUT_SECONDS: float = 10.0


class GitFacts(TypedDict):
    """The git metadata a stage result is built from."""

    branch: str
    fork_point: str
    commits: list[str]
    files: int
    lines_actual: int


def git_facts(
    worktree: Path,
    base_branch: str,
    *,
    timeout: float = GIT_FACTS_TIMEOUT_SECONDS,
) -> GitFacts:
    """Collect git metadata needed to build an AutoDevResult.

    Runs up to four git calls, each bounded by *timeout*. A failed merge-base
    (``CalledProcessError``) reads as "no fork point"; every other failure,
    ``subprocess.TimeoutExpired`` included, propagates. Runs git, so it must
    never be called with ``sessions_lock`` held (#2565).
    """

    def _git(*args: str) -> str:
        result = run_git(
            ["-C", str(worktree), *args],
            capture_output=True,
            check=True,
            timeout=timeout,
        )
        return result.stdout.strip()

    branch = _git("rev-parse", "--abbrev-ref", "HEAD")

    fork_point = ""
    with contextlib.suppress(subprocess.CalledProcessError):
        fork_point = _git("merge-base", "HEAD", f"origin/{base_branch}")

    commits: list[str] = []
    files = 0
    lines_actual = 0

    if fork_point:
        commits_out = _git("log", f"{fork_point}..HEAD", "--format=%H")
        commits = [c for c in commits_out.splitlines() if c]

        numstat_out = _git("diff", "--numstat", f"{fork_point}..HEAD")
        # Shared with worktree.compute_branch_diff_scope so every producer of
        # scope.files / scope.lines_actual counts a diff the same way (#1487).
        files, lines_actual = _parse_numstat_totals(numstat_out)

    return GitFacts(
        branch=branch,
        fork_point=fork_point,
        commits=commits,
        files=files,
        lines_actual=lines_actual,
    )
