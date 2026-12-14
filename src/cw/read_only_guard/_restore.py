"""Preserve, audit and restore a read-only role's attributable writes (#4249, R6-R8).

:func:`restore_write` runs once per refused turn and never raises a git
failure. It restores only when the write is attributable to the turn (R6):

- the before-snapshot was clean and on a branch, the branch is unchanged, and
  HEAD is unchanged or a descendant of the before-HEAD;
- the after-state has no unfinished operation and read the same twice (R7);
- no ignore source changed and the change is not to authoritative artifacts
  only;
- nothing it would unlink existed before the turn (an ignored entry) or is
  tolerated, no tolerated path rides a moved HEAD, and no attributable path
  is a directory entry.

Otherwise it touches nothing and records the refusal with ``why_not``.

An attributable write is handled under the worktree restore lock
(:func:`cw.codex_fix_loop.cycle_restore.worktree_restore_lock`): re-snapshot
(any difference is ambiguous), pin (``git add`` of new files,
``git stash create``, ``git update-ref`` under :data:`REF_ROOT`), record the
``read_only_role.refused`` audit event, and only then reset. It never calls
``preserve_and_reset`` (R8): that resets to the current HEAD and cannot undo a
commit, and its ref root is the one I2 restores from.

Paths are git argv as-is (``--literal-pathspecs``); anything logged or
recorded is C-quoted.
"""

from __future__ import annotations

import contextlib
import logging
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw._git import git_output, is_ancestor
from cw.events import record_event
from cw.exceptions import CwError
from cw.models.enums import OrchestratorEventType
from cw.read_only_guard._snapshot import ABSENT, path_digest, take_snapshot

if TYPE_CHECKING:
    from pathlib import Path

    from cw.codex_fix_loop.restore_report import CycleRestore
    from cw.read_only_guard._snapshot import TurnSnapshot

_log = logging.getLogger(__name__)

REF_ROOT = "refs/cw/read-only-role-writes"
MAX_EVENT_PATHS = 100
_LITERAL = "--literal-pathspecs"
_SURROGATE = "surrogateescape"
_SHORT_SHA = 12
_STAMP_FORMAT = "%Y%m%dT%H%M%S%f"
_UNSAFE_REF_CHARS = re.compile(r"[^A-Za-z0-9_.-]")
_INTENT_TO_ADD_STATUS = " A"
# Status codes whose path `git stash create` does not capture until staged:
# untracked, and intent-to-add.
_UNSTAGED_NEW_CODES = frozenset({"??", _INTENT_TO_ADD_STATUS})

WHY_BEFORE_DIRTY = "before_dirty"
WHY_DETACHED = "detached_head"
WHY_BRANCH_CHANGED = "branch_changed"
WHY_NOT_DESCENDANT = "head_not_descendant"
WHY_OPERATION = "unfinished_operation"
WHY_UNSTABLE = "after_state_unstable"
WHY_CHANGED_BEFORE_RESTORE = "changed_before_restore"
WHY_IGNORE_SOURCE = "ignore_source_changed"
WHY_PREEXISTING = "preexisting_path"
WHY_TOLERATED_AT_RISK = "tolerated_path_at_risk"
WHY_UNPINNABLE = "unpinnable_path"
WHY_ARTIFACT_ONLY = "artifact_only"
WHY_UNVERIFIABLE = "unverifiable"
WHY_PIN_FAILED = "pin_failed"
WHY_LOCK_FAILED = "restore_lock_failed"

STEP_COLLECT = "collect paths"
STEP_ADD = "git add"
STEP_STASH = "git stash create"
STEP_UPDATE_REF = "git update-ref"
STEP_AUDIT = "audit event"
STEP_RESET = "reset"
STEP_CHECKOUT = "checkout"
STEP_UNLINK = "unlink"
STEP_VERIFY = "verify restore"

_GIT_FAILURES = (subprocess.CalledProcessError, OSError)


@dataclass(frozen=True)
class Refusal:
    """Who refused: the turn's identity, carried into the event and the ref."""

    ticket_id: str
    client: str
    role: str


@dataclass(frozen=True)
class _Plan:
    """An attributable write: what to pin, restore and unlink."""

    paths: tuple[str, ...]
    in_head: frozenset[str]
    head_moved: bool
    unlink_digests: tuple[tuple[str, str], ...]


def quote_paths(paths: tuple[str, ...] | list[str]) -> list[str]:
    """Sorted, C-quoted spellings of *paths* (safe for events and logs)."""
    from cw.stage_verification.baseline import c_quote

    return sorted(c_quote(path) for path in paths)


def _cycle_restore(
    restored: bool,
    ref: str | None,
    why_not: str | None,
    *,
    head: str = "",
    paths: tuple[str, ...] = (),
    failed_step: str | None = None,
) -> CycleRestore:
    from cw.codex_fix_loop.restore_report import CycleRestore

    return CycleRestore(
        restored,
        ref,
        why_not,
        head_short=head[:_SHORT_SHA],
        dirty_paths=paths,
        failed_step=failed_step,
    )


def record_refusal(
    refusal: Refusal,
    *,
    head_before: str,
    head_after: str,
    paths: tuple[str, ...] | list[str],
    ref: str | None,
    reset_requested: bool,
    why_not: str | None,
    failed_step: str | None,
) -> bool:
    """Record one ``read_only_role.refused`` event; ``False`` if it failed."""
    quoted = quote_paths(paths)
    payload = {
        "ticket_id": refusal.ticket_id,
        "client": refusal.client,
        "role": refusal.role,
        "head_before": head_before,
        "head_after": head_after,
        "paths": quoted[:MAX_EVENT_PATHS],
        "paths_omitted": max(len(quoted) - MAX_EVENT_PATHS, 0),
        "ref": ref,
        "reset_requested": reset_requested,
        "why_not": why_not,
        "failed_step": failed_step,
    }
    try:
        record_event(
            OrchestratorEventType.READ_ONLY_ROLE_REFUSED,
            payload,
            correlation_id=refusal.ticket_id,
        )
    except (CwError, OSError, RuntimeError, TypeError, ValueError):
        _log.warning(
            "failed to record read_only_role.refused event: ticket=%s role=%s",
            refusal.ticket_id,
            refusal.role,
        )
        return False
    return True


def _ref_name(refusal: Refusal) -> str:
    from cw.review_engine.constants import role_slug

    stamp = datetime.now(UTC).strftime(_STAMP_FORMAT)
    ticket = _UNSAFE_REF_CHARS.sub("-", refusal.ticket_id) or "ticket"
    role = _UNSAFE_REF_CHARS.sub("-", role_slug(refusal.role)) or "role"
    return f"{REF_ROOT}/{ticket}/{role}-{stamp}"


def committed_paths(worktree: Path, before: str, after: str) -> tuple[str, ...]:
    """Paths a moved HEAD changed, both sides of a rename (``()`` if unmoved)."""
    if before == after:
        return ()
    out = git_output(
        ["diff", "--name-only", "--no-renames", "-z", before, after],
        cwd=worktree,
        errors=_SURROGATE,
    )
    return tuple(path for path in out.split("\0") if path)


def _in_tree(worktree: Path, tree: str, paths: tuple[str, ...]) -> frozenset[str]:
    if not paths:
        return frozenset()
    out = git_output(
        [_LITERAL, "ls-tree", "-r", "--name-only", "-z", tree, "--", *paths],
        cwd=worktree,
        errors=_SURROGATE,
    )
    return frozenset(path for path in out.split("\0") if path)


def _state_refusal(
    before: TurnSnapshot, after: TurnSnapshot, again: TurnSnapshot
) -> str | None:
    """The first ``why_not`` readable from the three snapshots alone."""
    checks = (
        (not before.clean, WHY_BEFORE_DIRTY),
        (before.branch is None, WHY_DETACHED),
        (after.branch != before.branch, WHY_BRANCH_CHANGED),
        (after != again, WHY_UNSTABLE),
        (bool(after.operations or after.unmerged), WHY_OPERATION),
        (after.ignore_sources != before.ignore_sources, WHY_IGNORE_SOURCE),
        (after.git_state() == before.git_state(), WHY_ARTIFACT_ONLY),
    )
    return next((why for failed, why in checks if failed), None)


def _changed_artifacts(before: TurnSnapshot, after: TurnSnapshot) -> tuple[str, ...]:
    """Authoritative artifact paths whose digests differ across the turn."""
    old, new = dict(before.artifacts), dict(after.artifacts)
    return tuple(
        sorted(
            path for path in old.keys() | new.keys() if old.get(path) != new.get(path)
        )
    )


def _path_refusal(
    worktree: Path,
    before: TurnSnapshot,
    after: TurnSnapshot,
    tolerated: frozenset[str],
    committed: tuple[str, ...],
) -> tuple[str | None, _Plan]:
    """Attribute the write's paths; return a ``why_not`` or the restore plan."""
    head_moved = after.head != before.head
    before_digests, after_digests = dict(before.digests), dict(after.digests)
    changed_content = {
        path
        for path in before_digests.keys() | after_digests.keys()
        if before_digests.get(path) != after_digests.get(path)
    }
    status_paths = set(after.status_paths())
    touched = status_paths | set(committed) | changed_content
    # Git may omit an assume-unchanged file from status and stash. Preserve it
    # for recovery instead of treating an empty pin as proof that it is safe.
    if changed_content - status_paths - set(committed):
        return WHY_UNPINNABLE, _Plan(
            tuple(sorted(touched - tolerated)), frozenset(), head_moved, ()
        )
    if head_moved and (
        touched & tolerated or before.tolerated_status or after.tolerated_status
    ):
        return WHY_TOLERATED_AT_RISK, _Plan((), frozenset(), head_moved, ())
    paths = tuple(sorted(touched - tolerated))
    in_head = _in_tree(worktree, before.head, paths)
    after_digests = dict(after.digests)
    unlink_digests = tuple(
        (path, after_digests[path])
        for path in paths
        if path not in in_head and path in after_digests
    )
    plan = _Plan(paths, in_head, head_moved, unlink_digests)
    exact_ignored, ignored_directories = _ignored_entry_index(before.ignored_entries)
    for path in paths:
        if (worktree / path).is_dir() and not (worktree / path).is_symlink():
            return WHY_UNPINNABLE, plan
        if path not in in_head and _was_ignored(
            path, exact_ignored, ignored_directories
        ):
            return WHY_PREEXISTING, plan
    return None, plan


def _ignored_entry_index(
    entries: frozenset[str],
) -> tuple[frozenset[str], frozenset[str]]:
    """Split exact ignored entries from collapsed ignored-directory prefixes."""
    exact = frozenset(entry for entry in entries if not entry.endswith("/"))
    directories = frozenset(
        entry.rstrip("/") for entry in entries if entry.endswith("/")
    )
    return exact, directories


def _was_ignored(path: str, exact: frozenset[str], directories: frozenset[str]) -> bool:
    """Check one path against the indexed ignored entries in O(path depth)."""
    if path in exact:
        return True
    parts = path.split("/")
    return any("/".join(parts[:index]) in directories for index in range(1, len(parts)))


def _unstage(worktree: Path, after: TurnSnapshot, added: list[str]) -> None:
    """Return *added* to how the turn left them, after a failed pin."""
    intent = [
        path
        for code, paths in after.status
        if code == _INTENT_TO_ADD_STATUS
        for path in paths
        if path in added
    ]
    remove = ["rm", "--cached", "--ignore-unmatch", "-q", "-f", "--"]
    try:
        git_output([_LITERAL, *remove, *added], cwd=worktree)
        if intent:
            git_output([_LITERAL, "add", "-N", "--", *intent], cwd=worktree)
    except _GIT_FAILURES:
        _log.warning("failed to unstage after a read-only role pin failure")


def _pin(
    worktree: Path,
    after: TurnSnapshot,
    plan: _Plan,
    tolerated: frozenset[str],
    refusal: Refusal,
) -> tuple[str | None, str | None]:
    """Pin the write; return ``(ref, None)`` or ``(None, failed_step)``."""
    new_files = sorted(
        path
        for code, paths in after.status
        if code in _UNSTAGED_NEW_CODES
        for path in paths
        if path in plan.paths and path not in tolerated and path not in plan.in_head
    )
    step = STEP_ADD
    added: list[str] = []
    try:
        if new_files:
            added = new_files
            git_output([_LITERAL, "add", "--", *new_files], cwd=worktree)
        step = STEP_STASH
        sha = git_output(["stash", "create"], cwd=worktree).strip()
        if not sha:
            if after.status:
                if added:
                    _unstage(worktree, after, added)
                return None, STEP_STASH
            sha = after.head
        step = STEP_UPDATE_REF
        ref = _ref_name(refusal)
        git_output(["update-ref", ref, sha], cwd=worktree)
    except _GIT_FAILURES:
        if added:
            _unstage(worktree, after, added)
        return None, step
    if added:
        _unstage(worktree, after, added)
    return ref, None


def _reset(
    worktree: Path, before: TurnSnapshot, plan: _Plan
) -> tuple[str | None, str | None]:
    """Undo the write; return the failed step, or ``None``."""
    step = STEP_RESET
    try:
        if plan.head_moved:
            git_output(["reset", "-q", "--hard", before.head], cwd=worktree)
            step = STEP_UNLINK
            if not _unlink_new_paths(worktree, plan):
                return WHY_CHANGED_BEFORE_RESTORE, STEP_UNLINK
            return None, None
        new = sorted(set(plan.paths) - plan.in_head)
        if new:
            # `reset -- <path>` fails on a path that neither HEAD nor the index has.
            remove = ["rm", "--cached", "--ignore-unmatch", "-q", "-f", "--"]
            git_output([_LITERAL, *remove, *new], cwd=worktree)
        tracked = sorted(plan.in_head)
        if tracked:
            git_output([_LITERAL, "reset", "-q", "HEAD", "--", *tracked], cwd=worktree)
        step = STEP_CHECKOUT
        if tracked:
            git_output([_LITERAL, "checkout", "HEAD", "--", *tracked], cwd=worktree)
        step = STEP_UNLINK
        if not _unlink_new_paths(worktree, plan):
            return WHY_CHANGED_BEFORE_RESTORE, STEP_UNLINK
    except _GIT_FAILURES:
        return None, step
    return None, None


def _unlink_new_paths(worktree: Path, plan: _Plan) -> bool:
    """Remove unchanged attributable files absent from before-HEAD.

    The second digest check is immediately before unlink, so a replacement
    written after attribution is left in place and reported as ambiguous.
    """
    expected = dict(plan.unlink_digests)
    for path in plan.paths:
        if path in plan.in_head:
            continue
        target = worktree / path
        if path not in expected:
            # A committed-only path is removed by reset --hard. If it
            # reappears, its post-turn contents were not part of the snapshot.
            if path_digest(target) != ABSENT:
                return False
            continue
        if path_digest(target) != expected[path]:
            return False
        if target.is_dir() and not target.is_symlink():
            return False
        with contextlib.suppress(FileNotFoundError):
            target.unlink()
    return True


@dataclass(frozen=True)
class RestoreRequest:
    """Everything one refused turn hands :func:`restore_write`."""

    worktree: Path
    before: TurnSnapshot
    after: TurnSnapshot
    again: TurnSnapshot
    tolerated: frozenset[str]
    refusal: Refusal
    recovery_refs: list[str]


def _stop(
    request: RestoreRequest, why: str, paths: tuple[str, ...], step: str | None = None
) -> CycleRestore:
    """Preserve and stop: touch nothing, record the refusal."""
    event_paths = set(paths)
    before_artifacts = dict(request.before.artifacts)
    after_artifacts = dict(request.after.artifacts)
    event_paths.update(
        path
        for path in before_artifacts.keys() | after_artifacts.keys()
        if before_artifacts.get(path) != after_artifacts.get(path)
    )
    before_sources = dict(request.before.ignore_sources)
    after_sources = dict(request.after.ignore_sources)
    event_paths.update(
        label
        for label in before_sources.keys() | after_sources.keys()
        if before_sources.get(label) != after_sources.get(label)
    )
    recorded_paths = tuple(sorted(event_paths))
    record_refusal(
        request.refusal,
        head_before=request.before.head,
        head_after=request.after.head,
        paths=recorded_paths,
        ref=None,
        reset_requested=False,
        why_not=why,
        failed_step=step,
    )
    return _cycle_restore(
        False, None, why, head=request.after.head, paths=paths, failed_step=step
    )


def _restore_locked(request: RestoreRequest, plan: _Plan) -> CycleRestore:
    worktree, before, after = request.worktree, request.before, request.after
    try:
        current = take_snapshot(worktree, tolerated=request.tolerated)
    except CwError:
        current = None
    # A hard reset also destroys tolerated edits, which equality ignores.
    if (
        current is None
        or current != after
        or (plan.head_moved and current.tolerated_status != after.tolerated_status)
    ):
        return _stop(request, WHY_CHANGED_BEFORE_RESTORE, plan.paths)
    ref, failed = _pin(worktree, after, plan, request.tolerated, request.refusal)
    if ref is None:
        return _stop(request, WHY_PIN_FAILED, plan.paths, failed)
    request.recovery_refs.append(ref)
    if not record_refusal(
        request.refusal,
        head_before=before.head,
        head_after=after.head,
        paths=tuple(sorted(set(plan.paths) | set(_changed_artifacts(before, after)))),
        ref=ref,
        reset_requested=True,
        why_not=None,
        failed_step=None,
    ):
        return _cycle_restore(
            False,
            ref,
            STEP_AUDIT,
            head=after.head,
            paths=plan.paths,
            failed_step=STEP_AUDIT,
        )
    try:
        current = take_snapshot(worktree, tolerated=request.tolerated)
    except CwError:
        current = None
    # Pinning and auditing can take long enough for another writer to change
    # the checkout. Never reset over that change; the already-recorded event
    # and the refusal warning report this ambiguous outcome.
    if (
        current is None
        or current != after
        or (plan.head_moved and current.tolerated_status != after.tolerated_status)
    ):
        return _cycle_restore(
            False,
            ref,
            WHY_CHANGED_BEFORE_RESTORE,
            head=after.head,
            paths=plan.paths,
        )
    why_not, failed = _reset(worktree, before, plan)
    if failed is None:
        try:
            restored = take_snapshot(worktree, tolerated=request.tolerated)
        except CwError:
            restored = None
        if restored is None or restored.git_state() != before.git_state():
            failed = STEP_VERIFY
    if failed is not None:
        return _cycle_restore(
            False,
            ref,
            why_not or failed,
            head=after.head,
            paths=plan.paths,
            failed_step=failed,
        )
    return _cycle_restore(True, ref, None, head=before.head, paths=plan.paths)


def _early_refusal(request: RestoreRequest, committed: tuple[str, ...]) -> str | None:
    """Why the write cannot be restored, judged before any path is planned."""
    before, after = request.before, request.after
    # A hard reset would erase a committed authoritative artifact along with
    # the rest of the commit. Preserve the whole change for operator recovery.
    if set(committed) & set(_changed_artifacts(before, after)):
        return WHY_ARTIFACT_ONLY
    why = _state_refusal(before, after, request.again)
    if (
        why is None
        and after.head != before.head
        and is_ancestor(request.worktree, before.head, after.head) is not True
    ):
        why = WHY_NOT_DESCENDANT
    return why


def restore_write(request: RestoreRequest) -> CycleRestore:
    """Restore an attributable write, or preserve and stop. Never raises."""
    from cw.codex_fix_loop.cycle_restore import worktree_restore_lock

    before, after = request.before, request.after
    try:
        committed = committed_paths(request.worktree, before.head, after.head)
    except _GIT_FAILURES:
        return _stop(request, WHY_PIN_FAILED, after.status_paths(), STEP_COLLECT)
    why = _early_refusal(request, committed)
    if why is not None:
        return _stop(
            request, why, tuple(sorted(set(after.status_paths()) | set(committed)))
        )
    try:
        why, plan = _path_refusal(
            request.worktree, before, after, request.tolerated, committed
        )
    except _GIT_FAILURES:
        return _stop(request, WHY_PIN_FAILED, after.status_paths(), STEP_COLLECT)
    if why is not None:
        return _stop(request, why, plan.paths or after.status_paths())
    try:
        with worktree_restore_lock(request.worktree):
            return _restore_locked(request, plan)
    except _GIT_FAILURES:
        return _stop(request, WHY_LOCK_FAILED, plan.paths)
