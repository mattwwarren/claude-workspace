"""Does merging the default branch conflict? One read-only git answer (#2979).

The default-branch merge policy (ADR-0022) has three rules: a branch that is
merely behind ``origin/<default>`` is never acted on; ``origin/<default>`` is
merged at most once, and only when the merge would conflict; and a clean merge
never causes a review. Every site that used to merge, rebase or park on
"behind" now asks this module first.

* :func:`merge_tree` is the only spawner for the probe, the tip rule and the
  REVIEW gate. The probe below uses it for "would this merge conflict?", and
  the tip rule (``cw.review_convergence._merge_tolerance``) uses it for "is
  this merge exactly the one git would write?". Two separate, pre-existing
  callers, ``repair_git._conflict_set`` (``cw.reconcile.review_recipes``) and
  the conflict listing in ``cw.pr_feedback``, each run their own
  ``git merge-tree --write-tree`` with their own parsing and are deliberately
  left alone. ``.claude/scripts/check_changelog_frozen.py`` (outside ``src/``)
  runs a third, stdlib-only ``--write-tree`` of its own and is left alone as
  well.
* :func:`probe_default_merge` answers ``up_to_date`` (``origin/<base>`` is
  already an ancestor of HEAD), ``clean`` (a merge would not conflict),
  ``conflict`` (it would; the conflicted files are named) or ``unavailable``
  (git could not tell: an unresolvable ref, a non-zero exit other than a
  conflict, an ``OSError``, a timeout, or a git older than 2.38 without
  ``--write-tree``).

Read-only: ``merge-tree --write-tree`` writes loose objects but touches
neither the index nor the worktree. **It never fetches.** A stale
``origin/<base>`` makes the probe wrongly answer ``up_to_date`` or ``clean``,
so every caller fetches first. Every git call is bounded by
:data:`PROBE_TIMEOUT_SECONDS`.

``merge_tree`` must run with ``cwd`` set to a non-bare worktree: the
``.gitattributes`` merge drivers (``CHANGELOG.md merge=union``) are read from
the working tree, so a bare repository would report a union-merged file as a
conflict.

The module is a leaf: it imports only :mod:`cw._git`. :func:`resolve_base`,
:func:`already_merged`, :func:`failure_detail`, :func:`git_bounded` and
:class:`GitFailedError` are public for ``cw.changelog_sync`` and, for the
bounded reads of the plan scope drift recovery (#4042),
``cw.dev_queue.scope_obsolescence`` (all but :func:`resolve_base`) and
``cw.dev_queue.scope_recovery`` (:func:`git_bounded` and
:class:`GitFailedError`).
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Literal

from cw._git import FULL_COMMIT_ID_RE, run_git

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

#: Bound, in seconds, on every git call this module makes (the figure
#: ``dispatch/pr_gate`` uses for ``gh``). A timeout reads as ``unavailable``.
PROBE_TIMEOUT_SECONDS: Final = 10.0

#: ``git merge-tree --write-tree`` exit codes: 0 is a clean merge, 1 is a
#: conflict. Anything else (129 for an unknown option on git < 2.38, 128 for an
#: unknown object) is an error.
_MERGE_TREE_CLEAN_RC: Final = 0
_MERGE_TREE_CONFLICT_RC: Final = 1

#: ``git merge-base --is-ancestor`` exit codes.
_IS_ANCESTOR_RC: Final = 0
_NOT_ANCESTOR_RC: Final = 1

#: Cap on the stderr text carried in a ``detail``.
_DETAIL_LIMIT: Final = 200

#: Cap on a ``detail`` that carries a failing command's output lines (#4070).
#: ``cw.changelog_sync.DETAIL_LIMIT`` re-exposes it; a hook block is ~430 chars.
OUTPUT_DETAIL_LIMIT: Final = 800

#: pre-commit's informational line prefix; such a line is never a failure reason.
_NOISE_PREFIX: Final = "[INFO]"


class HookStatus(StrEnum):
    """The verdict word ending pre-commit's per-hook status line (#4070).

    The one definition of the vocabulary: :data:`_HOOK_STATUS` is built from it
    and :attr:`failed` classifies it, so the line filter here and the block
    splitter in ``cw.changelog_sync`` cannot disagree about which hook failed.
    """

    PASSED = "Passed"
    SKIPPED = "Skipped"
    FAILED = "Failed"

    @property
    def failed(self) -> bool:
        """Whether the hook failed (any other verdict did not)."""
        return self is HookStatus.FAILED


#: pre-commit's per-hook status line, ``<name>....Passed|Skipped|Failed`` (#4070).
#: ``\.{3}`` rather than ``\.{3,}``: with ``search``, a run of N dots followed by
#: no status made the open-ended form quadratic in N; the last three dots of a
#: longer run match the same lines in linear time.
_HOOK_STATUS: Final = re.compile(
    r"\.{3}(?:\(no files to check\))?(?P<status>"
    + "|".join(status.value for status in HookStatus)
    + ")$"
)

#: ANSI CSI escapes, which ``pre-commit`` emits around a status when color is forced.
_ANSI_ESCAPE: Final = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

#: The ``- <key>: ...`` metadata lines pre-commit prints under a status line.
_HOOK_METADATA: Final = re.compile(
    r"- (?:hook id: |duration: |exit code: |files were modified by this hook)"
)


def hook_status(line: str) -> HookStatus | None:
    """The verdict a pre-commit status *line* ends with; ``None`` if it is none."""
    found = _HOOK_STATUS.search(line)
    return HookStatus(found["status"]) if found is not None else None


def is_hook_metadata(line: str) -> bool:
    """Whether *line* is one of the ``- <key>: ...`` lines under a status line."""
    return _HOOK_METADATA.match(line) is not None


MergeTreeStatus = Literal["clean", "conflict", "unavailable"]
ProbeState = Literal["up_to_date", "clean", "conflict", "unavailable"]


@dataclass(frozen=True)
class MergeTreeResult:
    """One ``git merge-tree --write-tree`` answer.

    ``tree`` is the written tree oid (set for ``clean`` and ``conflict``),
    ``conflicted_files`` the sorted conflicted paths (``conflict`` only), and
    ``detail`` a short human-readable reason (``unavailable`` only).
    """

    status: MergeTreeStatus
    tree: str | None
    conflicted_files: tuple[str, ...]
    detail: str


@dataclass(frozen=True)
class MergeProbe:
    """:func:`probe_default_merge`'s answer.

    ``base_sha`` is the ``origin/<base>`` commit that was probed (``None`` when
    it did not resolve), so a transcript shows which tip the answer is about.
    """

    state: ProbeState
    base_sha: str | None
    conflicted_files: tuple[str, ...]
    detail: str


class GitFailedError(Exception):
    """A git call that raised or timed out; its message is the detail."""


def git_bounded(
    worktree: Path, argv: list[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run git bounded by *timeout*; raise :class:`GitFailedError` on any failure."""
    try:
        return run_git(argv, cwd=worktree, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        msg = f"git {argv[0]} timed out after {timeout:g}s"
        raise GitFailedError(msg) from exc
    except (OSError, ValueError) as exc:
        msg = f"git {argv[0]} could not run: {exc}"
        raise GitFailedError(msg) from exc


def _output_reason(result: subprocess.CompletedProcess[str]) -> str:
    """Every stderr line, then stdout, that says something about the failure (#4070).

    Dropped: ANSI escapes, blank lines, ``[INFO]`` chatter, and every hook block
    that passed or was skipped (its status line, its ``- hook id:`` metadata
    and its output up to the next blank line), which would use up the cap ahead
    of the failing hook's report and could make a passing hook's id look like a
    failing one. A line after that block that is not hook output, such as a
    ``commit-msg`` rejection or a Git signing error, is kept. Git runs a hook
    with its stdout redirected to stderr, so a
    pre-commit verdict arrives on stderr; stdout is kept for git's own report,
    such as a failed merge's ``CONFLICT`` lines, and is scanned for blocks on its
    own so a passing block never swallows it.
    """
    lines = [
        line
        for stream in ((result.stderr or ""), (result.stdout or ""))
        for line in _failing_lines(stream)
    ]
    return "\n".join(lines) if lines else "no output"


class _Skip(StrEnum):
    """Where :func:`_failing_lines` is inside a passed or skipped hook's block."""

    NONE = "none"
    STATUS = "status"  # the status line was read; metadata may follow
    METADATA = "metadata"  # a ``- hook id:`` line was read; a blank line may follow
    OUTPUT = "output"  # the hook's own output, up to the next blank line


def _skip_after(state: _Skip, line: str) -> tuple[_Skip, bool]:
    """The next skip state after *line*, and whether *line* belongs to the block.

    pre-commit prints a verbose pass as the status line, the ``- `` metadata
    lines, a blank line, the hook's output and a closing blank line. A line that
    is none of those ends the block and is not part of it: it is git's own
    report or another hook's, and it is kept.
    """
    if not line.strip():
        if state in {_Skip.METADATA, _Skip.OUTPUT}:
            return (_Skip.OUTPUT if state is _Skip.METADATA else _Skip.NONE), True
        return _Skip.NONE, False
    if state is _Skip.OUTPUT:
        return _Skip.OUTPUT, True
    if state in {_Skip.STATUS, _Skip.METADATA} and _HOOK_METADATA.match(line):
        return _Skip.METADATA, True
    return _Skip.NONE, False


def _failing_lines(stream: str) -> list[str]:
    """The lines of one output *stream* outside every passed or skipped hook block."""
    kept: list[str] = []
    state = _Skip.NONE
    for raw in stream.splitlines():
        line = _ANSI_ESCAPE.sub("", raw)
        status = hook_status(line)
        if status is not None:
            state = _Skip.NONE if status.failed else _Skip.STATUS
            owned = not status.failed
        else:
            state, owned = _skip_after(state, line)
        if not owned and line.strip() and not line.startswith(_NOISE_PREFIX):
            kept.append(line)
    return kept


def failure_detail(
    argv0: str,
    result: subprocess.CompletedProcess[str],
    *,
    include_output: bool = False,
    scrub: Callable[[str], str] | None = None,
) -> str:
    """``git <argv0> exited <rc>: <reason>``, capped.

    The default reason is the first stderr line, capped at 200 characters.
    ``include_output`` (#4070) keeps the stderr and stdout lines instead (see
    :func:`_output_reason`), up to :data:`OUTPUT_DETAIL_LIMIT`, for a command
    whose failure is a hook's own report. *scrub* rewrites those kept lines
    before the cap: a caller that posts the detail passes its redaction here,
    since a cut made first can leave a secret's prefix that no longer matches.
    The default first-line reason takes *scrub* the same way, before its cap.
    """
    if include_output:
        reason = _output_reason(result)
        if scrub is not None:
            reason = scrub(reason)
        return f"git {argv0} exited {result.returncode}: {reason}"[:OUTPUT_DETAIL_LIMIT]
    lines = (result.stderr or "").strip().splitlines()
    reason = lines[0] if lines else "no output"
    if scrub is not None:
        reason = scrub(reason)
    return f"git {argv0} exited {result.returncode}: {reason}"[:_DETAIL_LIMIT]


def _unavailable_tree(detail: str) -> MergeTreeResult:
    return MergeTreeResult("unavailable", None, (), detail)


def merge_tree(
    worktree: Path,
    ours: str,
    theirs: str,
    *,
    timeout: float = PROBE_TIMEOUT_SECONDS,
) -> MergeTreeResult:
    """The tree a merge of *theirs* into *ours* would write, and its conflicts.

    Runs ``git merge-tree --write-tree --no-messages --name-only -z``. Its
    output is ``<tree oid> NUL`` then one ``<path> NUL`` per conflicted file;
    anything else is ``unavailable``, as is every exit other than 0 or 1.
    """
    argv = ["merge-tree", "--write-tree", "--no-messages", "--name-only", "-z"]
    try:
        result = git_bounded(worktree, [*argv, ours, theirs], timeout)
    except GitFailedError as exc:
        return _unavailable_tree(str(exc))
    if result.returncode not in {_MERGE_TREE_CLEAN_RC, _MERGE_TREE_CONFLICT_RC}:
        return _unavailable_tree(failure_detail("merge-tree", result))
    entries = result.stdout.split("\0")
    tree = entries[0].strip()
    if not FULL_COMMIT_ID_RE.fullmatch(tree) or entries[-1]:
        return _unavailable_tree("git merge-tree printed unreadable output")
    files = tuple(sorted({path for path in entries[1:-1] if path}))
    if result.returncode == _MERGE_TREE_CLEAN_RC:
        return MergeTreeResult("clean", tree, (), "")
    return MergeTreeResult("conflict", tree, files, "")


def resolve_base(worktree: Path, base: str, timeout: float) -> str:
    """The sha ``origin/<base>`` names; raise :class:`GitFailedError` if none."""
    ref = f"refs/remotes/origin/{base}^{{commit}}"
    result = git_bounded(worktree, ["rev-parse", "--verify", "--quiet", ref], timeout)
    sha = result.stdout.strip()
    if result.returncode != 0 or not FULL_COMMIT_ID_RE.fullmatch(sha):
        msg = f"origin/{base} does not resolve"
        raise GitFailedError(msg)
    return sha


def already_merged(
    worktree: Path, base_sha: str, timeout: float, *, head: str = "HEAD"
) -> bool:
    """Whether *base_sha* is an ancestor of *head* (HEAD by default).

    Raises on a git error.
    """
    result = git_bounded(
        worktree, ["merge-base", "--is-ancestor", base_sha, head], timeout
    )
    if result.returncode == _IS_ANCESTOR_RC:
        return True
    if result.returncode == _NOT_ANCESTOR_RC:
        return False
    raise GitFailedError(failure_detail("merge-base", result))


def probe_default_merge(
    worktree: Path,
    base: str,
    *,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    head: str = "HEAD",
) -> MergeProbe:
    """Whether merging ``origin/<base>`` into *head* (default HEAD) would conflict.

    At most three git calls (``rev-parse``, ``merge-base --is-ancestor``,
    ``merge-tree``), each bounded by *timeout*. Never raises: every git
    failure is ``unavailable`` with a ``detail``. Never fetches.
    """
    try:
        base_sha = resolve_base(worktree, base, timeout)
    except GitFailedError as exc:
        return MergeProbe("unavailable", None, (), str(exc))
    try:
        merged = already_merged(worktree, base_sha, timeout, head=head)
    except GitFailedError as exc:
        return MergeProbe("unavailable", base_sha, (), str(exc))
    if merged:
        return MergeProbe("up_to_date", base_sha, (), "")
    found = merge_tree(worktree, head, base_sha, timeout=timeout)
    if found.status == "unavailable":
        return MergeProbe("unavailable", base_sha, (), found.detail)
    return MergeProbe(found.status, base_sha, found.conflicted_files, "")
