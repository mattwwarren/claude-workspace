"""Re-home a CHANGELOG hunk that a release cut left in a released section (#3190).

A squash merge is a 3-way merge of the PR diff onto the current default
branch, and GitHub ignores the ``CHANGELOG.md merge=union`` driver. A release
cut inserts ``## [X.Y.Z]`` right under ``## [Unreleased]``; a PR bullet
appended lower in a subsection does not touch those lines, so the PR stays
``MERGEABLE`` and the bullet lands inside the freshly released section.

:func:`sync_changelog` fixes the branch before that merge happens. When
merging ``origin/<base>`` into HEAD would change a released section, it merges
``origin/<base>`` (``--no-ff``, one merge commit) with ``CHANGELOG.md``
replaced by :func:`cw.changelog_rebuild.rebuild_changelog`'s result: main's
text plus the branch's own ``[Unreleased]`` bullets. It has to be a merge,
not a plain commit on the old merge-base: the merge makes main an ancestor,
so the squash diff is just the bullets under ``[Unreleased]``.

With ``union_conflict`` (#3861) a second trigger applies to a non-default
base: when HEAD and ``origin/<base>`` both added ``CHANGELOG.md`` bullets, GitHub
reports the epic-child PR ``DIRTY`` while the local probe is clean. The call
then makes one plain ``git merge --no-ff`` of ``origin/<base>`` (no rebuild;
git's own union output), and refuses the default branch outright.

It never fetches a branch, never rebases and never pushes. Its one network
call is a best-effort fetch of ``origin``'s release tags, made only just before
a merge: the freeze hook run by that merge's commit needs the tags of every
release the merge brings in, and nothing else in the finalize path downloads
them (#4070). Anything it cannot do
safely (a rebuild refusal, a conflict, a dirty tree, an in-progress merge, a git
failure) writes nothing; a merge it started and could not finish is aborted.

CHANGELOG blobs are read byte-exact (``text=False``, decoded as UTF-8), the
``repair_git._show_blob`` discipline: text mode would translate CRLF and bare
CR before the rebuild's mixed-line-ending guard saw them, so the rebuilt text
keeps main's line endings and a mixed-ending file is refused.

Never spawns ``git merge-tree`` itself: :func:`cw.merge_probe.merge_tree` is
the one spawner (ADR-0022 invariant 1). Imports only :mod:`cw._git`,
:mod:`cw.merge_probe`, :mod:`cw.changelog_rebuild`,
:mod:`cw.redact_post_text`, :mod:`cw.repair_disposition` and
:mod:`cw.stage_verification.posted_text`.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Final, cast

from cw._git import run_git, run_git_unbounded
from cw.changelog_rebuild import (
    ChangelogRebuildError,
    rebuild_changelog,
    released_sections_changed,
)
from cw.merge_probe import (
    OUTPUT_DETAIL_LIMIT,
    PROBE_TIMEOUT_SECONDS,
    GitFailedError,
    already_merged,
    failure_detail,
    git_bounded,
    hook_status,
    is_hook_metadata,
    merge_tree,
    resolve_base,
)
from cw.redact_post_text import redact_secrets
from cw.repair_disposition import RepairDisposition
from cw.stage_verification.posted_text import (
    is_secret_scanner,
    withhold_secret_lines,
)

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "COMMIT_MESSAGE",
    "DETAIL_LIMIT",
    "DISPOSITION_DEFAULT_BASE",
    "DISPOSITION_DIRTY_WORKTREE",
    "UNION_COMMIT_MESSAGE",
    "ChangelogSync",
    "SyncState",
    "sync_changelog",
]


class SyncState(StrEnum):
    """The states returned by :func:`sync_changelog`."""

    CLEAN = "clean"
    MOVED = "moved"
    CONFLICT = "conflict"
    REFUSED = "refused"
    UNAVAILABLE = "unavailable"


#: The command-local disposition for a move refused over uncommitted changes.
DISPOSITION_DIRTY_WORKTREE: Final = "dirty_worktree"

#: The command-local disposition for ``--union-conflict`` on the default branch.
DISPOSITION_DEFAULT_BASE: Final = "default_branch_base"

#: The release-cut merge commit's message.
COMMIT_MESSAGE: Final = (
    "chore(changelog): merge the default branch and re-home CHANGELOG entries"
    " after a release cut (#3190)"
)

#: The sibling-bullet union merge's message (#3861).
UNION_COMMIT_MESSAGE: Final = (
    "chore(changelog): merge the epic base to clear a CHANGELOG union conflict"
    " GitHub reports (#3861)"
)

#: Bound on the release-tag fetch, the one network call.
TAG_FETCH_TIMEOUT_SECONDS: Final = 30.0

#: Release tags only, so no branch or tracking ref moves and no unrelated tag
#: lands in the shared checkout. The freeze check reads only ``vX.Y.Z`` tags, and
#: a refspec allows one ``*`` and no character class, so ``v*`` is the narrowest
#: name pattern: a tag named ``origin/<branch>`` would otherwise win over the
#: remote-tracking branch of that short name. ``--no-prune`` because a
#: ``fetch.prune`` config would otherwise delete local-only tags under this
#: refspec; ``--no-recurse-submodules`` keeps this a metadata fetch;
#: ``--no-write-fetch-head`` leaves a ``FETCH_HEAD`` a caller saved untouched.
#: The empty ``--refmap=`` drops the repo's configured ``remote.origin.fetch``
#: mappings, which git otherwise applies beside an explicit refspec: a forced
#: tag-to-branch mapping would move a branch every linked worktree shares, and a
#: tag-to-tracking-ref one would update tracking refs.
_TAG_FETCH_ARGV: Final = (
    "fetch",
    "--quiet",
    "--no-tags",
    "--no-prune",
    "--no-recurse-submodules",
    "--no-write-fetch-head",
    "--refmap=",
    "origin",
    "refs/tags/v*:refs/tags/v*",
)

_CHANGELOG: Final = "CHANGELOG.md"
#: Cap on ``ChangelogSync.detail``. A failing hook's own report is ~430 chars, so
#: this is the shared figure (#4070) the finalize note reuses; 300 cut the
#: second violation row.
DETAIL_LIMIT: Final = OUTPUT_DETAIL_LIMIT
#: Cap on a git reason quoted in an abort note, so the failure itself still fits.
_NOTE_REASON_LIMIT: Final = 200
_ORIGIN_PREFIX: Final = "origin/"
#: ``git`` subcommands whose whole failure output is kept, scrubbed (#4070): a
#: failed merge or commit prints a hook's own report. Any other command, the
#: tag fetch included, keeps only its first stderr line.
_OUTPUT_DETAIL_COMMANDS: Final = frozenset({"merge", "commit"})
#: pre-commit's own report lines, the only ones kept from a secret scanner's block.
_HOOK_REPORT_LINE: Final = re.compile(r"- (?:hook id: \S+|exit code: \d+)\s*")
_HOOK_ID_LINE: Final = re.compile(r"- hook id: (?P<id>\S+)\s*")
_SCANNER_WITHHELD: Final = (
    "secret-scanning hook output withheld: it may echo the matched secret"
)


@dataclass(frozen=True)
class ChangelogSync:
    """:func:`sync_changelog`'s answer (the ``cw worktree changelog-sync`` JSON).

    ``head_sha`` is HEAD after the call (the new merge commit when ``state``
    is ``moved``, else HEAD as it was), ``None`` if unreadable.
    ``disposition`` is ``None``, a ``RepairDisposition`` value from the
    rebuild, or :data:`DISPOSITION_DIRTY_WORKTREE` /
    :data:`DISPOSITION_DEFAULT_BASE`. ``inserted`` holds the verbatim bullets
    placed under ``[Unreleased]`` (``moved`` on the rebuild path only).
    A failed merge or commit (a pre-commit hook) carries the hook's own output
    lines in ``detail`` (#4070): secret-looking lines withheld, the rest
    redacted, then capped at :data:`DETAIL_LIMIT`. A failing secret scanner's
    block is withheld except its hook id and exit code lines; the other
    failing hooks' blocks keep their rows.
    """

    state: SyncState
    base_sha: str | None
    head_sha: str | None
    disposition: str | None
    conflicted_files: tuple[str, ...]
    inserted: tuple[str, ...]
    detail: str


@dataclass(frozen=True)
class _Move:
    """A move :func:`_apply` makes: merge *base_sha* and, when *text* is set,
    write it to ``CHANGELOG.md`` first; then commit with *message*.

    ``text is None`` is the plain union merge: git's own merge output is kept.
    """

    base_sha: str
    head_sha: str
    text: str | None
    inserted: tuple[str, ...]
    message: str = COMMIT_MESSAGE


def _answer(
    state: SyncState,
    base_sha: str | None,
    head_sha: str | None,
    *,
    disposition: str | None = None,
    conflicted_files: tuple[str, ...] = (),
    inserted: tuple[str, ...] = (),
    detail: str = "",
) -> ChangelogSync:
    return ChangelogSync(
        state,
        base_sha,
        head_sha,
        disposition,
        conflicted_files,
        inserted,
        detail[:DETAIL_LIMIT],
    )


def _withhold_scanner(lines: list[str]) -> list[str]:
    """A secret scanner's block as a notice plus its hook id and exit code lines."""
    return [_SCANNER_WITHHELD, *filter(_HOOK_REPORT_LINE.fullmatch, lines)]


def _opens_block(lines: list[str], index: int) -> bool:
    """Whether ``lines[index]`` is a failing hook's status line, per its metadata."""
    status = hook_status(lines[index])
    return (
        status is not None
        and status.failed
        and index + 1 < len(lines)
        and is_hook_metadata(lines[index + 1])
    )


def _failing_blocks(lines: list[str]) -> list[list[str]]:
    """*lines* split before each failing hook's ``<hook>....Failed`` status line.

    A status line opens a block only when pre-commit's ``- `` metadata line
    follows it: a hook's own output that merely ends in ``....Failed`` stays in
    the block it is in, so it cannot end a scanner block's withholding.

    The first block holds whatever precedes the first status line (git's own
    lines, or the whole output when pre-commit's layout is not recognised).
    """
    blocks: list[list[str]] = [[]]
    for index, line in enumerate(lines):
        if _opens_block(lines, index):
            blocks.append([])
        blocks[-1].append(line)
    return [block for block in blocks if block]


def _names_scanner(block: list[str]) -> bool:
    """Whether *block* is a secret scanner's report.

    A block that opens with a status line is that hook's: only its name and its
    ``- hook id:`` say what it is, so a Ruff diagnostic that merely names a
    ``test_gitleaks.py`` is not a scanner's report. A block with no status line
    (git's own lines, or output that did not split) cannot be attributed, so
    any scanner name in it withholds it whole.
    """
    if hook_status(block[0]) is None:
        return is_secret_scanner("\n".join(block), "")
    hook_ids = [
        found["id"] for line in block if (found := _HOOK_ID_LINE.fullmatch(line))
    ]
    return is_secret_scanner("", " ".join([block[0].partition("...")[0], *hook_ids]))


def _scrub_output(text: str) -> str:
    """A command's output made postable: scanner blocks withheld, secrets redacted.

    ``redact`` alone misses a short ``password = ...`` value, AWS key ids and
    vendor tokens. No line filter knows every shape a secret scanner may echo, so
    each failing hook's block that is a scanner's (:func:`_names_scanner`) is
    withheld whole, save its hook id and exit code lines; the other hooks'
    blocks keep their rows. Output that does not split into blocks is one block,
    so it is withheld whole when it names a scanner. *text* must already be free
    of passing hooks' blocks (:func:`cw.merge_probe.failure_detail` drops them),
    or a passing scanner would withhold another hook's report. The shared
    public-post redactor runs over everything kept, before any cap, so a token
    the cap would split is gone. It already covers ``cw._text.redact``'s shapes,
    in the order that leaves no tail behind, so no narrower pass runs first. It
    runs on the intact text, ahead of the per-line withholding: a line filter
    that removes a PEM ``-----BEGIN ... PRIVATE KEY-----`` opening, or an
    assignment whose value is on the next line, would leave the key body or the
    value for the redactor to miss.
    """
    kept: list[str] = []
    for block in _failing_blocks(text.splitlines()):
        if _names_scanner(block):
            kept.extend(_withhold_scanner(block))
        else:
            kept.extend(block)
    return withhold_secret_lines(redact_secrets("\n".join(kept)))


def _failure(argv0: str, result: subprocess.CompletedProcess[str]) -> GitFailedError:
    """The error for a failed git call; its text is redacted before any cap.

    A command in :data:`_OUTPUT_DETAIL_COMMANDS` keeps its output lines; every
    other command keeps its first stderr line, which may still quote a remote URL
    with a credential, so that line is redacted before its own cut too.
    """
    include = argv0 in _OUTPUT_DETAIL_COMMANDS
    scrub = _scrub_output if include else redact_secrets
    return GitFailedError(
        failure_detail(argv0, result, include_output=include, scrub=scrub)
    )


def _checked(
    worktree: Path, argv: list[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """:func:`git_bounded`, raising :class:`GitFailedError` on a non-zero exit."""
    result = git_bounded(worktree, argv, timeout)
    if result.returncode != 0:
        raise _failure(argv[0], result)
    return result


def _hooked(worktree: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    """A hook-running git call (merge, commit): unbounded, file-captured (#4269).

    Raises :class:`GitFailedError` on a launch failure or non-zero exit, with
    the same messages as :func:`git_bounded` / :func:`_checked`.
    """
    try:
        result = run_git_unbounded(argv, cwd=worktree)
    except (OSError, ValueError) as exc:
        msg = f"git {argv[0]} could not run: {exc}"
        raise GitFailedError(msg) from exc
    if result.returncode != 0:
        raise _failure(argv[0], result)
    return result


def _head_sha(worktree: Path, timeout: float) -> str | None:
    try:
        return _checked(
            worktree, ["rev-parse", "--verify", "HEAD"], timeout
        ).stdout.strip()
    except GitFailedError:
        return None


def _show_changelog(worktree: Path, rev: str, timeout: float) -> str | None:
    """``CHANGELOG.md`` at *rev*, byte-exact and UTF-8; ``None`` if absent."""
    what = f"git show {rev}:{_CHANGELOG}"
    try:
        exists = run_git(
            ["rev-parse", "--verify", "--quiet", f"{rev}:{_CHANGELOG}"],
            cwd=worktree,
            check=False,
            capture_output=True,
            timeout=timeout,
        )
        if exists.returncode == 1:
            return None
        if exists.returncode != 0:
            raise GitFailedError(failure_detail("rev-parse", exists))
        # ``run_git`` is annotated for the text default; ``text=False`` yields bytes.
        shown = cast(
            "subprocess.CompletedProcess[bytes]",
            run_git(
                ["show", f"{rev}:{_CHANGELOG}"],
                cwd=worktree,
                check=False,
                capture_output=True,
                text=False,
                timeout=timeout,
            ),
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"{what} timed out after {timeout:g}s"
        raise GitFailedError(msg) from exc
    except (OSError, ValueError) as exc:
        msg = f"{what} could not run: {exc}"
        raise GitFailedError(msg) from exc
    if shown.returncode != 0:
        stderr = shown.stderr or b""
        if isinstance(stderr, bytes):
            stderr_text = stderr.decode("utf-8", errors="replace")
        else:
            stderr_text = str(stderr)
        reason = stderr_text.strip().splitlines()
        detail = reason[0] if reason else "no output"
        message = f"{what} exited {shown.returncode}: {detail}"
        raise GitFailedError(message)
    try:
        return shown.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ChangelogRebuildError(
            RepairDisposition.CHANGELOG_UNPARSEABLE, f"{what} is not UTF-8: {exc}"
        ) from exc


def _plan_union(
    worktree: Path,
    base_sha: str,
    head: str,
    main: str | None,
    timeout: float,
) -> ChangelogSync | _Move:
    """The #3861 trigger: both sides added CHANGELOG bullets, so take a plain merge.

    Clean (no move) unless HEAD and the base each changed ``CHANGELOG.md``
    since the merge-base, and the base is not already an ancestor of HEAD.
    """
    if main is None or already_merged(worktree, base_sha, timeout):
        return _answer(SyncState.CLEAN, base_sha, head)
    merge_base = _checked(worktree, ["merge-base", "HEAD", base_sha], timeout)
    base_text = _show_changelog(worktree, merge_base.stdout.strip(), timeout)
    branch_text = _show_changelog(worktree, "HEAD", timeout)
    if base_text not in (branch_text, main):
        return _Move(
            base_sha,
            head,
            None,
            (),
            message=UNION_COMMIT_MESSAGE,
        )
    return _answer(SyncState.CLEAN, base_sha, head)


def _plan_move(
    worktree: Path,
    base: str,
    base_sha: str,
    head: str,
    tree: str,
    timeout: float,
    *,
    union_conflict: bool,
) -> ChangelogSync | _Move:
    """Steps 3-5: compare, check ancestry, rebuild. May raise for the caller."""
    main = _show_changelog(worktree, base_sha, timeout)
    merged = _show_changelog(worktree, tree, timeout)
    changed = (
        released_sections_changed(main, merged)
        if main is not None and merged is not None
        else ()
    )
    if main is None or not changed:
        if union_conflict:
            return _plan_union(worktree, base_sha, head, main, timeout)
        return _answer(SyncState.CLEAN, base_sha, head)
    if already_merged(worktree, base_sha, timeout):
        return _answer(
            SyncState.REFUSED,
            base_sha,
            head,
            disposition=RepairDisposition.CHANGELOG_RELEASED_SECTION_TOUCHED.value,
            detail=(
                f"origin/{base} is already an ancestor of HEAD, yet HEAD's"
                f" {_CHANGELOG} changes released section(s) {', '.join(changed)};"
                " a changelog-sync merge cannot fix that"
            ),
        )
    merge_base = _checked(worktree, ["merge-base", "HEAD", base_sha], timeout)
    base_text = _show_changelog(worktree, merge_base.stdout.strip(), timeout)
    branch_text = _show_changelog(worktree, "HEAD", timeout)
    rebuilt = rebuild_changelog(
        base=base_text or "", branch=branch_text or "", main=main
    )
    return _Move(base_sha, head, rebuilt.text, tuple(i.text for i in rebuilt.inserted))


def _settle(
    worktree: Path,
    base: str,
    base_sha: str,
    head: str,
    timeout: float,
    *,
    union_conflict: bool,
) -> ChangelogSync | _Move:
    """Steps 2-5 once ``origin/<base>`` and HEAD resolved."""
    found = merge_tree(worktree, "HEAD", base_sha, timeout=timeout)
    if found.status == "unavailable":
        return _answer(SyncState.UNAVAILABLE, base_sha, head, detail=found.detail)
    if found.status == "conflict" or found.tree is None:
        return _answer(
            SyncState.CONFLICT,
            base_sha,
            head,
            conflicted_files=found.conflicted_files,
            detail=(
                f"merging origin/{base} conflicts; this is not a misplaced-hunk"
                " case: take finalize Step 4c.5's conflict path"
            ),
        )
    try:
        return _plan_move(
            worktree,
            base,
            base_sha,
            head,
            found.tree,
            timeout,
            union_conflict=union_conflict,
        )
    except GitFailedError as exc:
        return _answer(SyncState.UNAVAILABLE, base_sha, head, detail=str(exc))
    except ChangelogRebuildError as exc:
        return _answer(
            SyncState.REFUSED,
            base_sha,
            head,
            disposition=exc.disposition.value,
            detail=exc.detail,
        )


def _resolve_default(worktree: Path, default_branch: str | None, timeout: float) -> str:
    """The default branch: the caller's name, else ``origin/HEAD``'s target.

    Raises :class:`GitFailedError` when ``origin/HEAD`` is unset, so the caller
    reports ``unavailable`` instead of guessing a default.
    """
    if default_branch is not None:
        return default_branch
    result = git_bounded(
        worktree,
        ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
        timeout,
    )
    name = result.stdout.strip().removeprefix(_ORIGIN_PREFIX)
    if result.returncode != 0 or not name:
        msg = (
            "origin/HEAD is unset or names no branch; cannot tell the default"
            " branch (pass the default branch explicitly)"
        )
        raise GitFailedError(msg)
    return name


def _default_base_refusal(
    worktree: Path,
    base: str,
    head: str | None,
    default_branch: str | None,
    timeout: float,
) -> ChangelogSync | None:
    """``--union-conflict`` is for a non-default base only; a refusal or ``None``."""
    try:
        default = _resolve_default(worktree, default_branch, timeout)
    except GitFailedError as exc:
        return _answer(SyncState.UNAVAILABLE, None, head, detail=str(exc))
    if base != default:
        return None
    return _answer(
        SyncState.REFUSED,
        None,
        head,
        disposition=DISPOSITION_DEFAULT_BASE,
        detail=(
            f"{base} is the default branch; --union-conflict is for a non-default"
            " base only (the release-cut path covers the default branch)"
        ),
    )


def _analyse(
    worktree: Path,
    base: str,
    head: str | None,
    timeout: float,
    *,
    union_conflict: bool,
    default_branch: str | None,
) -> ChangelogSync | _Move:
    """Steps 1-5: a finished answer, or the :class:`_Move` to make."""
    if union_conflict:
        refusal = _default_base_refusal(worktree, base, head, default_branch, timeout)
        if refusal is not None:
            return refusal
    try:
        base_sha = resolve_base(worktree, base, timeout)
    except GitFailedError as exc:
        return _answer(SyncState.UNAVAILABLE, None, head, detail=str(exc))
    if head is None:
        return _answer(
            SyncState.UNAVAILABLE, base_sha, None, detail="HEAD does not resolve"
        )
    return _settle(
        worktree, base, base_sha, head, timeout, union_conflict=union_conflict
    )


def _merge_in_progress(worktree: Path, timeout: float) -> bool:
    """Return whether a merge is in progress; raise if the probe failed."""
    argv = ["rev-parse", "--verify", "--quiet", "MERGE_HEAD"]
    result = git_bounded(worktree, argv, timeout)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise GitFailedError(failure_detail("rev-parse", result))


def _note_reason(exc: GitFailedError) -> str:
    """*exc* as one redacted, capped line, for quoting inside a note.

    The git output may quote a remote URL, so the whole collapsed message is
    redacted before the cap: a credential straddling the cap would otherwise
    lose its tail to the cut and leave a fragment the redactor cannot match.
    """
    return redact_secrets(" ".join(str(exc).split()))[:_NOTE_REASON_LIMIT]


def _abort_merge(worktree: Path, timeout: float) -> list[str]:
    """Run ``git merge --abort``; the note lines to report when the abort fails."""
    try:
        _checked(worktree, ["merge", "--abort"], timeout)
    except GitFailedError as exc:
        return [
            "the worktree is mid-merge, run `git merge --abort` by hand",
            f"git merge --abort failed ({_note_reason(exc)})",
        ]
    return []


def _abort(worktree: Path, move: _Move, detail: str, timeout: float) -> ChangelogSync:
    """Abort any merge this call started; the answer is ``unavailable``.

    Notes about the abort go ahead of *detail*, one per line: behind a long hook
    report they would be lost to :data:`DETAIL_LIMIT` (#4070).
    """
    notes: list[str] = []
    try:
        in_progress = _merge_in_progress(worktree, timeout)
    except GitFailedError as exc:
        notes.append(f"could not determine merge state ({_note_reason(exc)})")
        in_progress = True  # abort anyway: an unreadable state may be mid-merge
    if in_progress:
        notes = _abort_merge(worktree, timeout) + notes
    report = "\n".join([*notes, detail])
    return _answer(SyncState.UNAVAILABLE, move.base_sha, move.head_sha, detail=report)


def _fetch_release_tags(worktree: Path) -> list[str]:
    """Fetch ``origin``'s tags; the note lines to report if the move then fails.

    Best effort: offline, no remote or a local tag that differs from origin's
    never fails a sync that would otherwise succeed (git still writes the other
    tags in the last case).
    """
    try:
        _checked(worktree, list(_TAG_FETCH_ARGV), TAG_FETCH_TIMEOUT_SECONDS)
    except GitFailedError as exc:
        return [f"release tag fetch failed ({_note_reason(exc)})"]
    return []


def _merge_and_commit(worktree: Path, move: _Move, timeout: float) -> None:
    """The plain union merge, or the rebuild's merge, write and commit."""
    if move.text is None:
        _hooked(worktree, ["merge", "--no-ff", "-m", move.message, move.base_sha])
        return
    _hooked(worktree, ["merge", "--no-ff", "--no-commit", move.base_sha])
    (worktree / _CHANGELOG).write_bytes(move.text.encode("utf-8"))
    _checked(worktree, ["add", "--", _CHANGELOG], timeout)
    _hooked(worktree, ["commit", "-m", move.message])


def _refusal(worktree: Path, move: _Move, timeout: float) -> ChangelogSync | None:
    """An answer when the worktree may not take the move now (a merge in progress,
    uncommitted tracked changes, or an unreadable state); ``None`` if it may.
    """
    try:
        existing_merge = _merge_in_progress(worktree, timeout)
    except GitFailedError as exc:
        return _answer(
            SyncState.UNAVAILABLE, move.base_sha, move.head_sha, detail=str(exc)
        )
    if existing_merge:
        return _answer(
            SyncState.REFUSED,
            move.base_sha,
            move.head_sha,
            detail=(
                "worktree already has an in-progress merge; resolve or abort it"
                " before running changelog-sync"
            ),
        )
    argv = ["status", "--porcelain", "--untracked-files=no"]
    try:
        dirty = _checked(worktree, argv, timeout).stdout.strip()
    except GitFailedError as exc:
        return _answer(
            SyncState.UNAVAILABLE, move.base_sha, move.head_sha, detail=str(exc)
        )
    if dirty:
        return _answer(
            SyncState.REFUSED,
            move.base_sha,
            move.head_sha,
            disposition=DISPOSITION_DIRTY_WORKTREE,
            detail="tracked files have uncommitted changes; commit or stash them first",
        )
    return None


def _checked_out_ref(worktree: Path, timeout: float) -> str | None:
    """The branch ref HEAD names (``refs/heads/x``), ``""`` when detached.

    ``None`` when git could not say. One bounded ``symbolic-ref`` call: a commit
    id cannot tell two branches at the same commit apart, and this merge's
    commit lands on whichever branch is checked out.
    """
    try:
        result = git_bounded(worktree, ["symbolic-ref", "--quiet", "HEAD"], timeout)
    except GitFailedError:
        return None
    if result.returncode == 0:
        return result.stdout.strip()
    return "" if result.returncode == 1 else None


def _describe_ref(ref: str | None) -> str:
    if ref is None:
        return "an unreadable HEAD"
    return ref or "a detached HEAD"


def _head_moved(
    worktree: Path, move: _Move, ref_before: str, timeout: float
) -> ChangelogSync | None:
    """An answer when HEAD's commit or checked-out branch changed; else ``None``.

    ``head_sha`` in the answer is the HEAD observed now (``None`` when it does
    not resolve), not the planned one. An unreadable branch is never "unchanged":
    two failed probes prove nothing about which branch is checked out.
    """
    head = _head_sha(worktree, timeout)
    if head is None:
        return _answer(
            SyncState.UNAVAILABLE,
            move.base_sha,
            None,
            detail="HEAD does not resolve after the release tag fetch",
        )
    if head != move.head_sha:
        detail = (
            f"HEAD moved from {move.head_sha} to {head} during the release"
            " tag fetch; run changelog-sync again"
        )
    else:
        ref = _checked_out_ref(worktree, timeout)
        if ref == ref_before:
            return None
        detail = (
            f"the checked-out branch changed from {_describe_ref(ref_before)} to"
            f" {_describe_ref(ref)} during the release tag fetch; run"
            " changelog-sync again"
        )
    return _answer(SyncState.REFUSED, move.base_sha, head, detail=detail)


def _changed_during_fetch(
    worktree: Path,
    move: _Move,
    ref_before: str,
    timeout: float,
    fetch_notes: list[str],
) -> ChangelogSync | None:
    """An answer when the worktree changed while the tag fetch ran; else ``None``.

    The fetch is bounded by 30 s, so the checks made before it can be stale: a
    merge another process started would make this call's own merge fail, and the
    abort would then discard that other merge; a moved HEAD would make the
    prepared rebuild overwrite the newer ``CHANGELOG.md``; a different branch
    (or a detached HEAD) at the same commit would take this call's merge commit.
    No merge was started here, so nothing is aborted: the call answers and
    writes nothing. *ref_before* is :func:`_checked_out_ref` from before the fetch.
    """
    answer = _refusal(worktree, move, timeout)
    if answer is None:
        answer = _head_moved(worktree, move, ref_before, timeout)
    if answer is None:
        return None
    detail = "\n".join([*fetch_notes, answer.detail])
    return replace(answer, detail=detail[:DETAIL_LIMIT])


def _apply(worktree: Path, move: _Move, timeout: float) -> ChangelogSync:
    """Steps 6-7: checks, tag fetch, re-checks, merge, write, commit; abort on failure.

    The re-check after the fetch keeps an answer from a changed worktree from
    ever reaching :func:`_abort` (see :func:`_changed_during_fetch`).
    """
    refusal = _refusal(worktree, move, timeout)
    if refusal is not None:
        return refusal
    ref_before = _checked_out_ref(worktree, timeout)
    if ref_before is None:
        # Nothing to compare the post-fetch branch with, and equal failures
        # would read as "unchanged": refuse before the fetch, writing nothing.
        return _answer(
            SyncState.REFUSED,
            move.base_sha,
            move.head_sha,
            detail=(
                "the checked-out branch could not be read before the release"
                " tag fetch; run changelog-sync again"
            ),
        )
    fetch_notes = _fetch_release_tags(worktree)
    changed = _changed_during_fetch(worktree, move, ref_before, timeout, fetch_notes)
    if changed is not None:
        return changed
    try:
        _merge_and_commit(worktree, move, timeout)
    except (GitFailedError, OSError) as exc:
        return _abort(worktree, move, "\n".join([*fetch_notes, str(exc)]), timeout)
    except BaseException:
        # Why: the merge and commit have no clock, so a Ctrl-C on a hung hook
        # is how they end; it must not leave a MERGE_HEAD behind.
        _abort(worktree, move, "interrupted", timeout)
        raise
    return _answer(
        SyncState.MOVED,
        move.base_sha,
        _head_sha(worktree, timeout),
        inserted=move.inserted,
    )


def sync_changelog(
    worktree: Path,
    base: str,
    *,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    union_conflict: bool = False,
    default_branch: str | None = None,
) -> ChangelogSync:
    """Merge ``origin/<base>`` with a rebuilt CHANGELOG when a cut misfiled it.

    ``clean`` when merging ``origin/<base>`` keeps every released section as
    ``origin/<base>`` has it (or either side lacks a ``CHANGELOG.md``);
    ``moved`` after one merge commit; ``conflict`` when ``origin/<base>``
    does not merge cleanly; ``refused`` for a rebuild refusal, a branch that
    already contains ``origin/<base>``, an in-progress merge, uncommitted
    tracked changes, a HEAD or checked-out branch that changed during the
    release tag fetch (the checks are made again after it), or
    ``union_conflict`` on the default branch (the ancestor refusal carries
    disposition ``changelog_released_section_touched``; the in-progress one
    carries none; the default-branch one carries ``default_branch_base``);
    ``unavailable`` for a git failure.

    ``union_conflict`` (#3861) opts into the sibling-bullet union merge: when
    HEAD and ``origin/<base>`` both changed ``CHANGELOG.md`` since the
    merge-base, make one plain ``git merge --no-ff`` (never a rebuild) and
    report ``moved``. ``default_branch`` names the repo default for that refusal;
    omitted, it is read from ``origin/HEAD``.

    Never raises (an interrupt aborts the merge and is re-raised) and never
    fetches a branch: ``origin/<base>`` is merged as the caller left it. Before
    a merge, and only then, ``origin``'s release tags are fetched best-effort
    (#4070), bounded by :data:`TAG_FETCH_TIMEOUT_SECONDS`. Every other git call
    is bounded by *timeout* except the merge and the commit, which run the
    repo's own hooks and take no limit (#4269).
    """
    head = _head_sha(worktree, timeout)
    analysed = _analyse(
        worktree,
        base,
        head,
        timeout,
        union_conflict=union_conflict,
        default_branch=default_branch,
    )
    if isinstance(analysed, ChangelogSync):
        return analysed
    return _apply(worktree, analysed, timeout)
