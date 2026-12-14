"""State shared by the plan scope drift recovery of an adopted row (#4042).

Owns the recovery refusal, the park episode and its ownership predicate, the
lookup of the parking session, the facts a caller reads for the recovery
guards, the receipt replay rules and the replan archive. Runs no subprocess.

``cw.reconcile`` and ``cw.session_retention`` reach back into ``cw.dev_queue``,
so both are loaded at call time. The executor and client configuration are read
by the caller and arrive as :class:`RecoveryFacts`.
"""

from __future__ import annotations

import hashlib
import importlib
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.auto_dev_result import PLAN_SCOPE_DRIFT_BLOCKER_REASON
from cw.config import load_state
from cw.dev_queue.lifecycle import transition_task_status
from cw.exceptions import CwError
from cw.models import TERMINAL_SESSION_STATUSES, QueueItemStatus
from cw.models.enums import TERMINAL_QUEUE_STATUSES
from cw.models.scope_recovery import (
    SCOPE_ARCHIVE_INCOMPLETE_DISPOSITION,
    ArchivedArtifact,
    blocker_digest,
    invalidate_open_retry,
    restored_park,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from datetime import datetime

    from cw.models import ClientConfig, DevQueueStore, Session, Stage, TicketTask
    from cw.models.scope_recovery import ScopeRecoveryAction, ScopeRecoveryReceipt

_log = logging.getLogger(__name__)

_RECOVERY_TOKEN: Final = re.compile(r"recovery-[0-9a-f]{64}")

CW_DIRECTORY: Final = ".cw"
PLAN_FILE_NAME: Final = "plan.md"
PLAN_ARTIFACT_NAMES: Final[tuple[str, ...]] = (PLAN_FILE_NAME, "plan-draft.md")
# The ``.cw/`` entries a replan archives, in the order they are moved.
ARCHIVE_NAMES: Final[tuple[str, ...]] = (
    *PLAN_ARTIFACT_NAMES,
    "review-convergence.json",
    "review-convergence",
    "review-engine",
    "review-confirm-job",
    "review-park-findings.json",
    "review-findings",
    "review-findings-round.json",
    "prep-pr-convergence.json",
)
_ARCHIVE_PARENT: Final = "archive"
_ARCHIVE_PREFIX: Final = "scope-replan-"
_BOTH_PRESENT: Final = "both the file and its archived copy exist"
_COPY_DIFFERS: Final = "the archived copy differs from the recorded hash"
_ARCHIVE_SYMLINKED: Final = "the archive path is a symbolic link"


class ScopeRecoveryNotAppliedError(CwError):
    """A recovery or blocker binding refused before any queue or file change.

    ``reason`` is the refusal code. ``session_ids`` names the live sessions of a
    ``live_session`` refusal. ``replan_available`` is set when a retry was
    refused while a reviewed replan remains eligible.
    """

    def __init__(
        self,
        reason: str,
        *,
        session_ids: tuple[str, ...] = (),
        replan_available: bool = False,
    ) -> None:
        self.reason = reason
        self.session_ids = session_ids
        self.replan_available = replan_available
        super().__init__(f"Plan scope drift recovery not applied ({reason}).")


def is_recovery_park_token(value: str) -> bool:
    """Whether *value* has the shape of ``scope_decision.recovery.park_token``."""
    return _RECOVERY_TOKEN.fullmatch(value) is not None


# -- the park episode ---------------------------------------------------------


class ParkEpisode(NamedTuple):
    """The park a recovery acts on.

    ``parked_at`` is the row's current ``completed_at``, the identity a blocker
    binding and a receipt record. ``owned_until`` is the latest instant the
    parking session may have started.
    """

    session_id: str | None
    parked_at: datetime | None
    owned_until: datetime | None


def park_episode(task: TicketTask) -> ParkEpisode:
    """The row's park episode.

    A restored park with no ``session_id`` takes the original session id and
    park time from the receipt that restored it.
    """
    if task.session_id is None and (receipt := restored_park(task)) is not None:
        return ParkEpisode(receipt.session_id, task.completed_at, receipt.parked_at)
    return ParkEpisode(task.session_id, task.completed_at, task.completed_at)


def session_blocker_digest(ticket_id: str, session: Session | None) -> str | None:
    """The digest of the scope drift blocker *session* recorded for *ticket_id*.

    None when the session records no ``blocked`` ``plan_scope_drift`` result for
    the ticket.
    """
    result = None if session is None else session.last_result
    if (
        result is None
        or result.get("ticket_id") != ticket_id
        or result.get("status") != "blocked"
    ):
        return None
    blocker = result.get("blocker")
    if (
        not isinstance(blocker, dict)
        or blocker.get("reason") != PLAN_SCOPE_DRIFT_BLOCKER_REASON
    ):
        return None
    details = blocker.get("details")
    return blocker_digest(
        PLAN_SCOPE_DRIFT_BLOCKER_REASON,
        details if isinstance(details, str) else None,
    )


def _is_peer(task: TicketTask, row: TicketTask) -> bool:
    identity = (task.client, task.ticket_id, task.created_at)
    if (row.client, row.ticket_id, row.created_at) == identity:
        return False
    if row.status in TERMINAL_QUEUE_STATUSES:
        return False
    same_client = row.client == task.client
    return (
        (same_client and row.ticket_id == task.ticket_id)
        or (same_client and task.branch is not None and row.branch == task.branch)
        or (
            task.adopted_pr_url is not None
            and row.adopted_pr_url == task.adopted_pr_url
        )
    )


def has_peer_row(task: TicketTask, rows: Iterable[TicketTask]) -> bool:
    """Whether another non-terminal row shares ticket, branch or adopted PR."""
    return any(_is_peer(task, row) for row in rows)


def episode_owner_matches(
    task: TicketTask,
    rows: Iterable[TicketTask],
    session: Session | None,
    *,
    parked_at: datetime,
    digest: str,
) -> bool:
    """Whether *task* alone owns the park *session* recorded.

    No peer row shares the work, and the session belongs to this client and
    ticket, started between the row's creation and *parked_at*, and recorded the
    scope drift blocker named by *digest*.
    """
    if session is None or has_peer_row(task, rows):
        return False
    reconcile = importlib.import_module("cw.reconcile")
    named: str | None = reconcile.ticket_id_for_session(session.name)
    return (
        session.client == task.client
        and named == task.ticket_id
        and task.created_at <= session.started_at <= parked_at
        and session_blocker_digest(task.ticket_id, session) == digest
    )


class ParkSessionRecord(NamedTuple):
    """The parking session's record, and whether it came from an archive."""

    session: Session | None
    archived: bool


_NO_RECORD: Final = ParkSessionRecord(None, archived=False)


def load_park_session(session_id: str | None) -> ParkSessionRecord:
    """The session with exactly *session_id*: hot state first, then the archives.

    A deleted record and an unreadable store both give no record.
    """
    if not session_id:
        return _NO_RECORD
    retention = importlib.import_module("cw.session_retention")
    try:
        state = load_state()
        for session in state.sessions:
            if session.id == session_id:
                return ParkSessionRecord(session, archived=False)
        found: Session | None = retention.find_session_by_id(session_id, state=state)
    except (CwError, OSError, ValueError) as exc:
        _log.warning("park session %s unreadable: %s", session_id, exc)
        return _NO_RECORD
    if found is None or found.id != session_id:
        return _NO_RECORD
    return ParkSessionRecord(found, archived=True)


class RecoveryFacts(NamedTuple):
    """What the recovery guards read outside the queue.

    ``client`` is None when the client is unknown or its config unreadable.
    ``session`` is the episode's session record, if any.
    """

    client: ClientConfig | None
    stages: list[Stage]
    session: Session | None
    session_archived: bool
    plan_backend: str
    impl_backend: str


type RecoveryFactsReader = Callable[[TicketTask], RecoveryFacts]


def _rebindable_session_id(
    receipt: ScopeRecoveryReceipt, client_name: str, session: Session | None
) -> str | None:
    """The original session id a restored park may bind to, else None.

    Only the exact record, of this client, finished, in the receipt's worktree.
    Anything else would hold a lane slot or name another tree.
    """
    if (
        session is None
        or session.id != receipt.session_id
        or session.client != client_name
        or session.status not in TERMINAL_SESSION_STATUSES
        or str(session.worktree_path) != receipt.worktree
    ):
        return None
    return session.id


def invalidate_scope_retry(
    task: TicketTask, reason: str, *, hot_session: Session | None
) -> None:
    """Close the open retry as invalidated and restore its IMPL drift park.

    The park is a new episode: a new ``completed_at`` outdates every token and
    binding, the original blocker digest is restored and the receipt records
    when. *hot_session* is the receipt's session as read from hot state; the row
    binds it only when it still matches. A row with no open retry is left alone.
    The caller holds the queue lock and saves.
    """
    receipt = invalidate_open_retry(task, reason)
    if receipt is None:
        return
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        blocked_reason=PLAN_SCOPE_DRIFT_BLOCKER_REASON,
        unproductive=False,
    )
    task.park_blocker_digest = receipt.blocker_digest
    task.session_id = _rebindable_session_id(receipt, task.client, hot_session)
    receipt.restored_parked_at = task.completed_at


# -- receipts -----------------------------------------------------------------


class AppliedReceipt(NamedTuple):
    """A receipt and the row that carries it."""

    task: TicketTask
    receipt: ScopeRecoveryReceipt


def find_applied_receipt(
    store: DevQueueStore, ticket_id: str, client_name: str, token: str
) -> AppliedReceipt | None:
    """The receipt that applied the park named by *token*, on any ticket row."""
    return next(
        (
            AppliedReceipt(task, receipt)
            for task in store.tasks
            if task.ticket_id == ticket_id and task.client == client_name
            for receipt in reversed(task.scope_recoveries)
            if receipt.park_token == token
        ),
        None,
    )


def stale_receipt_reason(
    applied: AppliedReceipt,
    selected: TicketTask,
    *,
    action: ScopeRecoveryAction,
    expected_head: str,
) -> str | None:
    """Why *applied* is history rather than the effective transition, or None.

    *selected* is the row a command on this ticket acts on now. The first
    condition that holds wins.
    """
    task, receipt = applied
    conditions = (
        ("other_action", receipt.action != action),
        ("stale_head", receipt.head_sha != expected_head),
        (
            "owner_changed",
            task is not selected or task.created_at != receipt.row_created_at,
        ),
        ("row_cancelled", task.status == QueueItemStatus.CANCELLED),
        ("retry_invalidated", receipt.state == "invalidated"),
        (
            "park_replaced",
            receipt.superseded_at is not None
            or task.scope_recoveries[-1] is not receipt,
        ),
    )
    return next((code for code, holds in conditions if holds), None)


# -- the replan archive -------------------------------------------------------


class ArchiveOutcome(NamedTuple):
    """Whether a replan's archive is complete; else what is left and why."""

    complete: bool
    names: tuple[str, ...] = ()
    cause: str = ""


def file_digest(path: Path) -> str | None:
    """sha256 of the regular, non-symlink file at *path*, else None."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def archive_manifest(worktree: Path) -> list[ArchivedArtifact]:
    """The ``.cw/`` entries present in *worktree* that a replan will archive."""
    source = worktree / CW_DIRECTORY
    return [
        ArchivedArtifact(
            name=name,
            sha256=file_digest(source / name) if name in PLAN_ARTIFACT_NAMES else None,
        )
        for name in ARCHIVE_NAMES
        if os.path.lexists(source / name)
    ]


def _archive_entry(source: Path, copy: Path, sha256: str | None) -> str | None:
    """Move one entry into the archive; return why it could not be, or None.

    An entry already moved counts as done only while its archived copy still has
    the recorded hash.
    """
    if os.path.lexists(source):
        if os.path.lexists(copy):
            return _BOTH_PRESENT
        try:
            copy.parent.mkdir(parents=True, exist_ok=True)
            source.rename(copy)
        except OSError as exc:
            # The OS reason only: the message would carry worktree paths into
            # the receipt, stderr and the event payload.
            return exc.strerror or type(exc).__name__
        return None
    if os.path.lexists(copy) and sha256 is not None and file_digest(copy) != sha256:
        return _COPY_DIFFERS
    return None


def _move_artifacts(receipt: ScopeRecoveryReceipt) -> list[tuple[str, str]]:
    """Move the receipt's artifacts; return ``(name, cause)`` for each failure."""
    entries = receipt.archived or []
    cw_dir = Path(receipt.worktree) / CW_DIRECTORY
    parent = cw_dir / _ARCHIVE_PARENT
    target = parent / f"{_ARCHIVE_PREFIX}{receipt.transition_id}"
    # The worktree is worker-writable: a link would move files out of it.
    if any(path.is_symlink() for path in (cw_dir, parent, target)):
        return [(entry.name, _ARCHIVE_SYMLINKED) for entry in entries]
    moved = (
        (e.name, _archive_entry(cw_dir / e.name, target / e.name, e.sha256))
        for e in entries
    )
    return [(name, cause) for name, cause in moved if cause is not None]


def finish_scope_archive(
    task: TicketTask, receipt: ScopeRecoveryReceipt
) -> ArchiveOutcome:
    """Finish a replan's archive. Idempotent; the caller holds the queue lock.

    On completion the receipt settles, and a row parked because the archive was
    incomplete returns to PENDING with its signature hold untouched. The caller
    saves the row.
    """
    failures = _move_artifacts(receipt)
    if failures:
        names = tuple(name for name, _ in failures)
        cause = "; ".join(dict.fromkeys(cause for _, cause in failures))
        _log.warning(
            "scope replan archive incomplete: ticket=%s client=%s names=%s cause=%s",
            task.ticket_id,
            task.client,
            ",".join(names),
            cause,
        )
        return ArchiveOutcome(complete=False, names=names, cause=cause)
    receipt.state = "settled"
    if (
        task.status == QueueItemStatus.BLOCKED_ON_USER
        and task.disposition == SCOPE_ARCHIVE_INCOMPLETE_DISPOSITION
    ):
        transition_task_status(task, QueueItemStatus.PENDING)
        task.session_id = None
    return ArchiveOutcome(complete=True)
