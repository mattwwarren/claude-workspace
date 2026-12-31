"""The read-only turn guard: snapshot before, verify after (#4249, R3, R4, R9, R10).

Every read-only model turn (reviewer roles, plan stations, engine roles and
the aggregator, the one-turn engine turn, the PLAN and FINALIZE turns, Claude
reviewers and the courier) runs inside one guard::

    guard.before()
    try:
        result = runner.run(...)
    finally:
        guard.verify()   # a violation outranks the turn's return or exception

:meth:`ReadOnlyTurnGuard.before` fails closed: an unreadable state raises
:class:`ReadOnlyTurnRefusedError` with the stage's ``codex_error`` and details
``read_only_guard_snapshot_failed``, and the turn is not launched.
:meth:`ReadOnlyTurnGuard.verify` reads the after-state twice; an unreadable
one is ``read_only_role_wrote`` with details ``unverifiable``, and any change
is handed to :func:`cw.read_only_guard._restore.restore_write` and then
always refused with ``read_only_role_wrote``.

:class:`ScratchTurnGuard` is the git-free variant for turns whose cwd is a
scratch directory (R9): it hashes every file there except the excluded result
and schema names, never restores, and records the event.

Details carry the role, the HEAD change and up to ten C-quoted paths, never
diff text or file content.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cw.exceptions import CwError
from cw.read_only_guard._restore import (
    Refusal,
    RestoreRequest,
    committed_paths,
    quote_paths,
    record_refusal,
    restore_write,
)
from cw.read_only_guard._snapshot import (
    diff_snapshots,
    scratch_diff,
    scratch_snapshot,
    take_snapshot,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.codex_fix_loop.restore_report import CycleRestore
    from cw.models import TicketTask
    from cw.read_only_guard._snapshot import SnapshotDiff, TurnSnapshot

_log = logging.getLogger(__name__)

READ_ONLY_ROLE_WROTE = "read_only_role_wrote"
SNAPSHOT_FAILED = "read_only_guard_snapshot_failed"
UNVERIFIABLE = "unverifiable"
#: The stage reason a failed before-snapshot carries (``codex_error``).
CODEX_ERROR_REASON = "codex_error"
MAX_DETAIL_PATHS = 10
_SHORT_SHA = 12

PLAN_ROLE = "codex-plan"
FINALIZE_ROLE = "codex-finalize"
AGGREGATOR_ROLE = "engine-aggregator"
ENGINE_TURN_ROLE = "engine-turn"
COURIER_ROLE = "tracker-courier"
SESSION_REVIEW_ROLE = "codex-review-session"
CLAUDE_SESSION_REVIEW_ROLE = "claude-review-session"

_WARNING = (
    "read-only role write refused: ticket=%s client=%s role=%s head=%s -> %s "
    "reset=%s ref=%s why_not=%s failed_step=%s"
)


class ReadOnlyTurnRefusedError(CwError):
    """A guarded turn was refused: before-snapshot failure or a write.

    ``reason`` is the blocker reason (``codex_error`` or
    ``read_only_role_wrote``), ``details`` the blocker details, ``role`` the
    guarded role, and ``diff`` what changed (``None`` with no after-state).
    ``restored`` (#4397) is True only when the write was reset, the git state
    was read back equal to the before-state, and no authoritative artifact
    changed.
    """

    __slots__ = ("details", "diff", "reason", "restored", "role")

    def __init__(
        self,
        reason: str,
        details: str,
        *,
        role: str,
        diff: SnapshotDiff | None = None,
        restored: bool = False,
    ) -> None:
        super().__init__(f"{reason}: {details}")
        self.reason = reason
        self.details = details
        self.role = role
        self.diff = diff
        self.restored = restored

    @property
    def snapshot_failed(self) -> bool:
        """Whether this is the fail-closed before-snapshot refusal."""
        return self.details == SNAPSHOT_FAILED


def format_details(
    role: str, head_before: str, head_after: str, paths: list[str]
) -> str:
    """``role=<r>; head=<a> -> <b>|unchanged; paths=<p1, p2 (+N more)>|none``."""
    head = (
        "unchanged"
        if head_before == head_after
        else f"{head_before[:_SHORT_SHA]} -> {head_after[:_SHORT_SHA]}"
    )
    quoted = quote_paths(paths)
    shown = ", ".join(quoted[:MAX_DETAIL_PATHS]) or "none"
    more = len(quoted) - MAX_DETAIL_PATHS
    suffix = f" (+{more} more)" if more > 0 else ""
    return f"role={role}; head={head}; paths={shown}{suffix}"


def _snapshot_failed(refusal: Refusal) -> ReadOnlyTurnRefusedError:
    _log.warning(
        "read-only guard could not snapshot before the turn: ticket=%s client=%s "
        "role=%s",
        refusal.ticket_id,
        refusal.client,
        refusal.role,
    )
    return ReadOnlyTurnRefusedError(
        CODEX_ERROR_REASON, SNAPSHOT_FAILED, role=refusal.role
    )


def _unverifiable(refusal: Refusal, head_before: str) -> ReadOnlyTurnRefusedError:
    record_refusal(
        refusal,
        head_before=head_before,
        head_after="",
        paths=(),
        ref=None,
        reset_requested=False,
        why_not=UNVERIFIABLE,
        failed_step=None,
    )
    _log.warning(
        _WARNING,
        refusal.ticket_id,
        refusal.client,
        refusal.role,
        head_before[:_SHORT_SHA],
        "",
        False,
        None,
        UNVERIFIABLE,
        None,
    )
    return ReadOnlyTurnRefusedError(
        READ_ONLY_ROLE_WROTE, UNVERIFIABLE, role=refusal.role
    )


def _log_refusal(refusal: Refusal, diff: SnapshotDiff, outcome: CycleRestore) -> None:
    _log.warning(
        _WARNING,
        refusal.ticket_id,
        refusal.client,
        refusal.role,
        diff.head_before[:_SHORT_SHA],
        diff.head_after[:_SHORT_SHA],
        outcome.restored,
        outcome.ref,
        outcome.why_not,
        outcome.failed_step,
    )


class ReadOnlyTurnGuard:
    """Snapshot a worktree around one read-only turn; restore and refuse writes."""

    def __init__(
        self,
        worktree: Path,
        role: str,
        tolerated: frozenset[str] = frozenset(),
        *,
        ticket_id: str,
        client: str,
        recovery_refs: list[str],
        authored: frozenset[str] = frozenset(),
    ) -> None:
        self.worktree = worktree
        self.role = role
        self.tolerated = tolerated
        self.authored = authored
        self.recovery_refs = recovery_refs
        self._refusal = Refusal(ticket_id=ticket_id, client=client, role=role)
        self._before: TurnSnapshot | None = None

    @property
    def snapshot(self) -> TurnSnapshot | None:
        """The before-snapshot, once :meth:`before` succeeded."""
        return self._before

    def before(self) -> None:
        """Take the before-snapshot; refuse to launch when it cannot be read."""
        try:
            self._before = take_snapshot(
                self.worktree, tolerated=self.tolerated, authored=self.authored
            )
        except CwError:
            raise _snapshot_failed(self._refusal) from None

    def verify(self) -> None:
        """Compare the after-state with the before-state; refuse any write."""
        before = self._before
        if before is None:
            msg = "ReadOnlyTurnGuard.verify() called before before()"
            raise RuntimeError(msg)
        try:
            after = take_snapshot(
                self.worktree,
                tolerated=self.tolerated,
                log_tolerated=True,
                authored=self.authored,
            )
            if after == before:
                return
            # Only recovery needs to establish that the change is stable.
            again = take_snapshot(
                self.worktree, tolerated=self.tolerated, authored=self.authored
            )
        except CwError:
            raise _unverifiable(self._refusal, before.head) from None
        diff = diff_snapshots(before, after)
        try:
            committed = committed_paths(self.worktree, before.head, after.head)
        except (subprocess.CalledProcessError, OSError):
            committed = ()
        paths = sorted(set(diff.paths) | set(committed))
        outcome = restore_write(
            RestoreRequest(
                worktree=self.worktree,
                before=before,
                after=after,
                again=again,
                tolerated=self.tolerated,
                refusal=self._refusal,
                recovery_refs=self.recovery_refs,
                authored=self.authored,
            )
        )
        _log_refusal(self._refusal, diff, outcome)
        raise ReadOnlyTurnRefusedError(
            READ_ONLY_ROLE_WROTE,
            format_details(self.role, diff.head_before, diff.head_after, paths),
            role=self.role,
            diff=diff,
            # The restore's own check reads git state only, and a reset never
            # touches a gitignored ``.cw/`` artifact.
            restored=outcome.restored and after.artifacts == before.artifacts,
        )


class ScratchTurnGuard:
    """Hash a scratch cwd around one turn; refuse any stray file (R9)."""

    def __init__(
        self,
        scratch: Path,
        role: str,
        *,
        ticket_id: str,
        client: str,
        exclude: frozenset[str],
    ) -> None:
        self.scratch = scratch
        self.role = role
        self.exclude = exclude
        self._refusal = Refusal(ticket_id=ticket_id, client=client, role=role)
        self._before: tuple[tuple[str, str], ...] | None = None

    def before(self) -> None:
        """Hash the scratch directory; refuse to launch when it cannot be read."""
        try:
            self._before = scratch_snapshot(self.scratch, self.exclude)
        except CwError:
            raise _snapshot_failed(self._refusal) from None

    def verify(self) -> None:
        """Refuse any file the turn wrote, changed or removed in the scratch dir."""
        before = self._before
        if before is None:
            msg = "ScratchTurnGuard.verify() called before before()"
            raise RuntimeError(msg)
        try:
            after = scratch_snapshot(self.scratch, self.exclude)
        except CwError:
            raise _unverifiable(self._refusal, "") from None
        paths = scratch_diff(before, after)
        if not paths:
            return
        record_refusal(
            self._refusal,
            head_before="",
            head_after="",
            paths=paths,
            ref=None,
            reset_requested=False,
            why_not=None,
            failed_step=None,
        )
        _log.warning(
            _WARNING,
            self._refusal.ticket_id,
            self._refusal.client,
            self.role,
            "",
            "",
            False,
            None,
            None,
            None,
        )
        raise ReadOnlyTurnRefusedError(
            READ_ONLY_ROLE_WROTE,
            format_details(self.role, "", "", list(paths)),
            role=self.role,
        )


@dataclass(frozen=True)
class TurnOwner:
    """The ticket and client a guarded turn runs for (A2: no unowned default).

    ``recovery_refs`` is an out-list: every ref a restore pins is appended, so
    a CLI caller can print it.
    """

    ticket_id: str
    client: str
    tolerated: frozenset[str] = frozenset()
    recovery_refs: list[str] = field(default_factory=list)

    @classmethod
    def for_task(
        cls,
        task: TicketTask,
        *,
        tolerated: frozenset[str] = frozenset(),
        recovery_refs: list[str] | None = None,
    ) -> TurnOwner:
        """The owner of a dev-queue task's turns."""
        return cls(
            ticket_id=task.ticket_id,
            client=task.client,
            tolerated=tolerated,
            recovery_refs=recovery_refs if recovery_refs is not None else [],
        )

    def guard(
        self,
        worktree: Path,
        role: str,
        *,
        authored: frozenset[str] = frozenset(),
    ) -> ReadOnlyTurnGuard:
        """A worktree guard for one turn of *role*.

        *authored* names the ``.cw/`` artifacts the role is told to write (#4601).
        """
        return ReadOnlyTurnGuard(
            worktree,
            role,
            self.tolerated,
            ticket_id=self.ticket_id,
            client=self.client,
            recovery_refs=self.recovery_refs,
            authored=authored,
        )

    def scratch_guard(
        self, scratch: Path, role: str, *, exclude: frozenset[str]
    ) -> ScratchTurnGuard:
        """A scratch-directory guard for one turn of *role*."""
        return ScratchTurnGuard(
            scratch,
            role,
            ticket_id=self.ticket_id,
            client=self.client,
            exclude=exclude,
        )
