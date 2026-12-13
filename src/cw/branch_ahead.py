"""Commits-ahead measurement for a ticket branch (#1870).

Answers one question: **how many commits does this worktree's HEAD carry that
``origin/<default_branch>`` does not?** Zero means the branch exists but holds
nothing — there is no diff to review, nothing to ship, and no scope decision an
operator could meaningfully approve. Two sibling measurements share the module
and its contracts: ``current_head_sha`` (#2123) and ``merge_in_progress``
(#2421, whether ``MERGE_HEAD`` is still set in the worktree). #4053:
``merge_in_progress`` reads the worktree's git directory and runs no
subprocess, so Rule 5a may call it under ``sessions_lock``; the two
``git``-backed siblings are unchanged.

Two hard contracts, the ones ``dispatch/branch_freshness`` also documents:

* **Fail open, never raise.** Every unresolvable state (no worktree, no
  ``origin/<default>`` ref, git missing, a non-zero git exit, an unparseable
  count) resolves to ``None`` — "unmeasurable" — which callers must treat as
  "no evidence", never as "zero". The three-valued return is the whole point:
  conflating ``None`` with ``0`` would park every ticket whose git state cannot
  be read, and conflating ``0`` with ``None`` would restore the silent
  empty-diff advance this module exists to stop.
* **No network calls.** The dispatch-side caller runs inside the dispatch
  loop's ``dev_queue_lock()`` critical section. This reads the *already-fetched*
  local ``origin/<default_branch>`` ref and never fetches.

**Why a top-level module rather than one under ``cw.dispatch``.**
``branch_freshness`` is the gate-side sibling and would be the natural home,
but it lives inside the ``dispatch`` package, and
``dispatch/routing.py`` imports ``cw.codex_review`` at module top. Putting this
module under ``cw.dispatch.*`` would foreclose ``cw.codex_review`` ever
importing it directly: a ``codex_review`` -> ``dispatch`` -> ``codex_review``
cycle. In practice, ``codex_review._verdict``'s own empty-diff check reuses the
pre-existing ``cw.worktree.compute_branch_diff_scope`` instead (a diff-stat
measurement it already had to hand — see Adopted Assumption #4 in the ticket's
plan), so today's only consumer is ``cw.dispatch.review_gates``. The top-level
placement still keeps the door open without the cycle risk. ``cw.worktree`` —
whose ``_run_git`` this reuses — is likewise unavailable as a home: it is already over
CLAUDE.md's ~1000-line module ceiling.
"""

from __future__ import annotations

import stat
from typing import TYPE_CHECKING

from cw.installed_resolve import gitdir_of
from cw.worktree import _run_git

if TYPE_CHECKING:
    from pathlib import Path


def commits_ahead_of_default(
    worktree_path: Path | None, default_branch: str
) -> int | None:
    """Return HEAD's commit count ahead of ``origin/<default_branch>``.

    ``0`` means measured-and-empty (the #1870 gate condition), a positive int
    means measured-with-work, and ``None`` means the measurement could not be
    taken at all. Callers MUST distinguish the last from the first.

    A ``git rev-list --count origin/<default_branch>..HEAD`` probe returning
    the raw count rather than a bool, so a caller
    can tell "measured empty" apart from "unmeasurable". Note this is a
    commit-count measurement, distinct from ``compute_branch_diff_scope``'s
    diff-stat measurement that ``codex_review._verdict`` uses for the same
    concept — the two can disagree on a content-empty commit (e.g. an
    ``--allow-empty`` commit: this returns a positive count, diff-stat reports
    0/0).
    """
    if worktree_path is None or not worktree_path.exists():
        return None
    try:
        result = _run_git(
            "rev-list",
            "--count",
            f"origin/{default_branch}..HEAD",
            cwd=worktree_path,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def current_head_sha(worktree_path: Path | None) -> str | None:
    """Return *worktree_path*'s current HEAD sha, or ``None`` if unmeasurable (#2123).

    Same fail-open-never-raise contract as ``commits_ahead_of_default`` above,
    and the same three-valued discipline: every unresolvable state (no
    worktree, git missing, a non-zero git exit, an empty stdout) resolves to
    ``None``, never to a partial or guessed sha. Single-arg -- HEAD needs no
    ``default_branch`` and reads no remote ref, so unlike its sibling this
    cannot fail on an unfetched ``origin/<default>``.

    The *consumer* supplies the policy, not this function.
    ``dispatch.review_gates._should_gate_for_review_staleness`` treats ``None``
    as fail-CLOSED -- the opposite of what ``_should_gate_for_empty_diff`` does
    with its sibling's ``None`` -- because "is this review current?" has no
    safe answer without a measurement. Keeping the measurement opinion-free is
    what lets the two callers disagree.
    """
    if worktree_path is None or not worktree_path.exists():
        return None
    try:
        result = _run_git("rev-parse", "HEAD", cwd=worktree_path, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    # An empty string would compare unequal to every real sentinel sha and read
    # as a *mismatch* downstream rather than as "unmeasurable". Both park, but
    # conflating them would hide which one actually happened.
    return result.stdout.strip() or None


def merge_in_progress(worktree_path: Path | None) -> bool | None:
    """Return whether *worktree_path* is mid-merge, or ``None`` if unmeasurable (#2421).

    ``True`` means ``MERGE_HEAD`` exists in the worktree's own git directory: a
    merge was started and never concluded by a commit. Staging a resolution with
    ``git add`` is not enough -- only the merge commit clears it. Same
    fail-open-never-raise contract as the two siblings above;
    ``dispatch.impl_gates`` supplies the fail-closed policy for ``None``.

    #4053: a filesystem read, no subprocess, so it is safe under
    ``sessions_lock`` (ADR-0019). ``MERGE_HEAD`` is a per-worktree pseudo-ref,
    and git's own in-progress check (``wt_status``) is file existence, so this
    matches ``git rev-parse --verify -q MERGE_HEAD`` for a worktree root. It
    diverges in three corners, all on purpose: no walk-up from a subdirectory,
    no object validation of the SHA, and a ``.git`` pointer that names a
    missing git directory is unmeasurable (``None``), not ``False``.
    """
    if worktree_path is None:
        return None
    # The whole resolution is guarded: on Python 3.13 ``exists``/``is_dir``/
    # ``is_file`` propagate ``PermissionError``, and ``gitdir_of`` guards only
    # its read. Python 3.14 swallows the error in those predicates instead, so
    # the MERGE_HEAD probe uses an explicit ``stat()``: ``is_file`` would
    # report an unreadable git directory as a measured "no merge".
    try:
        if not worktree_path.exists():
            return None
        git_dir = gitdir_of(worktree_path / ".git")
        if git_dir is None or not git_dir.is_dir():
            return None
        return _is_regular_file(git_dir / "MERGE_HEAD")
    except OSError:
        return None


def _is_regular_file(path: Path) -> bool:
    """``Path.is_file`` that raises when *path* cannot be read.

    Only a missing file is ``False``; every other ``OSError`` propagates.
    """
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISREG(mode)
