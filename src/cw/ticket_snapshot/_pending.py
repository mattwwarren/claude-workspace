"""Ticket documents a session left in its worktree, recorded later by cw (#4599).

A sandboxed session cannot always write cw's state directory. Its
``cw ticket snapshot`` run then leaves the submission in
``<worktree>/.cw/ticket-submissions/``, one immutable file per run, and cw
records it: before the row advances (reconcile routing, the consume path, the
operator settle), at the Stop hook, or at the next run of the command.

**The files are session input.** A submission carries the tracker document and
no verdict: a ``trust`` or ``recorded`` key in a file is dropped, and
``agent_authored`` is computed again. On a GitHub client no file is ever opened:
its name only says that a fetch was not recorded, and cw fetches the ticket
itself. The client, ticket and session always come from cw's own state.

**Access.** ``.cw`` and the directory below it are opened one component at a time
without following a link, and every list, unlink, append and move goes through
that descriptor, so a planted link never makes cw touch anything elsewhere. Only
names of the submission form are looked at. A file is opened without following
or blocking, must be regular, and is size-checked before it is parsed. A file
that fails is moved to ``ticket-submissions-rejected`` beside the spool.

cw creates the spool 0700 and each file 0600. A spool or a file with any group
or other permission bit was not written by cw, such as one that arrived with a
branch checkout, and is refused. A checkout under a 077 umask has no such bit
and is not told apart.

**Concurrency.** A writer only creates new names. A consumer claims a file with
a non-blocking ``flock`` on the file itself and skips one held elsewhere. A file
is unlinked only while claimed and only after its own record returned.

**Staleness.** A document is recorded with the time it was submitted, clamped to
now, and never replaces a newer row snapshot. A superseded one still flags a
contradicting author id (:func:`~cw.ticket_snapshot._record.carry_conflicts`).

:func:`ingest_pending`, :func:`ingest_for_session` and
:func:`ingest_for_events` never raise: a bad file must not stop routing.
"""

import contextlib
import errno
import fcntl
import logging
import os
import re
import stat
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from cw.config import get_client, load_state
from cw.exceptions import CwError, LockTimeoutError
from cw.models import ClientConfig, OrchestratorEvent, Session
from cw.ticket_snapshot._fetch import (
    StdinDocument,
    snapshot_from_document,
    snapshot_from_github,
)
from cw.ticket_snapshot._models import MAX_SNAPSHOT_BYTES, normalize_ticket_id
from cw.ticket_snapshot._record import carry_conflicts, current_row, record_snapshot
from cw.ticket_snapshot._refresh import emit_degraded, is_github

_log = logging.getLogger("cw.ticket_snapshot")

_CW_DIR: Final = ".cw"
SPOOL_DIR_NAME: Final = "ticket-submissions"
REJECTED_DIR_NAME: Final = "ticket-submissions-rejected"
SUBMISSION_NAME_RE: Final = re.compile(r"\d{8}T\d{12}Z-[0-9a-f]{32}(\.retry)?\.json")
_NAME_TIME_FORMAT: Final = "%Y%m%dT%H%M%S%fZ"
_SUFFIX: Final = ".json"
_RETRY_SUFFIX: Final = ".retry.json"
_DIR_MODE: Final = 0o700
_FILE_MODE: Final = 0o600
_SHARED_BITS: Final = stat.S_IRWXG | stat.S_IRWXO
_SCHEMA_VERSION: Final = 1
_REASON_RECORD_FAILED: Final = "record_failed"

#: One file: the largest snapshot plus the envelope around it.
MAX_SUBMISSION_BYTES: Final = MAX_SNAPSHOT_BYTES + 64 * 1024
#: Per ingest: names opened, files recorded, and document bytes recorded.
MAX_OPENED: Final = 256
MAX_ATTEMPTED: Final = 16
MAX_ATTEMPTED_BYTES: Final = 2 * MAX_SNAPSHOT_BYTES

#: What a record step or the fetch before it can fail with.
_RECORD_ERRORS: Final = (OSError, CwError, ValueError, RecursionError)


class PendingSubmission(BaseModel):
    """One spool file. Unknown keys are dropped, so a stored verdict is ignored."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = Field(default=_SCHEMA_VERSION, le=_SCHEMA_VERSION)
    client: str
    ticket_id: str
    #: Self-reported, for the log only.
    session_id: str | None = None
    submitted_at: AwareDatetime
    #: None on a GitHub client, where the file only says "fetch again".
    document: StdinDocument | None


class _InvalidSubmissionError(Exception):
    """A spool file that is not a readable submission; its message is a class."""


# --- directory and name access ---


@contextlib.contextmanager
def _open_dir(worktree: Path, leaf: str, *, create: bool = False) -> Iterator[int]:
    """A descriptor of ``<worktree>/.cw/<leaf>``.

    An ``OSError`` for a link, and for a spool with group or other bits.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    with contextlib.ExitStack() as stack:
        fd = os.open(worktree, flags)
        stack.callback(os.close, fd)
        for name in (_CW_DIR, leaf):
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, _DIR_MODE, dir_fd=fd)
            fd = os.open(name, flags | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        if leaf == SPOOL_DIR_NAME and os.fstat(fd).st_mode & _SHARED_BITS:
            why = "group or other access"
            raise PermissionError(errno.EPERM, why)
        yield fd


@contextlib.contextmanager
def _spool(worktree: Path) -> Iterator[int | None]:
    """The spool's descriptor; None when there is none or it is refused."""
    with contextlib.ExitStack() as stack:
        fd: int | None = None
        try:
            fd = stack.enter_context(_open_dir(worktree, SPOOL_DIR_NAME))
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log.warning(
                "ticket submission directory refused worktree=%s error=%s",
                worktree,
                type(exc).__name__,
            )
        yield fd


def _ordered_names(spool_fd: int) -> list[str]:
    """Submission names only: fresh ones oldest first, then the retries."""
    names = [n for n in os.listdir(spool_fd) if SUBMISSION_NAME_RE.fullmatch(n)]
    return sorted(names, key=lambda name: (name.endswith(_RETRY_SUFFIX), name))


def list_pending(worktree: Path) -> list[str]:
    """The submission names in *worktree*'s spool. Opens no file."""
    with _spool(worktree) as fd:
        return [] if fd is None else _ordered_names(fd)


def remove_pending(worktree: Path, names: Sequence[str]) -> None:
    """Unlink *names* from the spool; a name of another form is ignored."""
    with _spool(worktree) as fd:
        if fd is None:
            return
        for name in names:
            if SUBMISSION_NAME_RE.fullmatch(name) is None:
                continue
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                _log.warning(
                    "ticket submission not removed name=%s error=%s",
                    name,
                    type(exc).__name__,
                )


def append_pending(
    worktree: Path,
    *,
    client: str,
    ticket_id: str,
    session_id: str | None,
    document: StdinDocument | None,
) -> Path:
    """Leave one submission in *worktree*'s spool; raises ``OSError`` on failure.

    The file appears complete under its final name or not at all.
    """
    now = datetime.now(UTC)
    submission = PendingSubmission(
        client=client,
        ticket_id=ticket_id,
        session_id=session_id,
        submitted_at=now,
        document=document,
    )
    name = f"{now.strftime(_NAME_TIME_FORMAT)}-{uuid.uuid4().hex}{_SUFFIX}"
    temporary = f".{name}.tmp"
    with _open_dir(worktree, SPOOL_DIR_NAME, create=True) as fd:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            with os.fdopen(
                os.open(temporary, flags, _FILE_MODE, dir_fd=fd), "wb"
            ) as handle:
                handle.write(submission.model_dump_json().encode("utf-8"))
            os.rename(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=fd)
            raise
    return worktree / _CW_DIR / SPOOL_DIR_NAME / name


# --- claiming ---


@dataclass(frozen=True)
class ClaimedSubmission:
    """A valid submission this process holds the lock of."""

    name: str
    submission: PendingSubmission
    document: StdinDocument
    spool_fd: int

    def finish(self) -> None:
        """Remove the file: its record returned."""
        os.unlink(self.name, dir_fd=self.spool_fd)

    def keep_for_retry(self) -> None:
        """Keep the file under its retry name, behind every fresh submission."""
        if self.name.endswith(_RETRY_SUFFIX):
            return
        retry = self.name.removesuffix(_SUFFIX) + _RETRY_SUFFIX
        try:
            os.rename(
                self.name, retry, src_dir_fd=self.spool_fd, dst_dir_fd=self.spool_fd
            )
        except OSError as exc:
            _log.warning(
                "ticket submission not renamed for retry name=%s error=%s",
                self.name,
                type(exc).__name__,
            )


def _degrade(client: str, ticket_id: str, reason: str) -> None:
    """One ``ticket.snapshot_degraded`` of kind ``submission``, when a row exists."""
    row = current_row(ticket_id, client)
    if row is None:
        _log.warning(
            "ticket submission degraded with no row ticket_id=%s client=%s reason=%s",
            ticket_id,
            client,
            reason,
        )
        return
    emit_degraded(row, kind="submission", reason=reason, stage=row.stage.value)


def _set_aside(worktree: Path, spool_fd: int, name: str, why: str) -> None:
    """Move an invalid file out of the spool; left where it is when that fails."""
    _log.warning("ticket submission invalid name=%s error=%s", name, why)
    try:
        with _open_dir(worktree, REJECTED_DIR_NAME, create=True) as rejected_fd:
            os.rename(name, name, src_dir_fd=spool_fd, dst_dir_fd=rejected_fd)
    except OSError as exc:
        _log.warning(
            "ticket submission not set aside name=%s error=%s",
            name,
            type(exc).__name__,
        )


def _open_submission(spool_fd: int, name: str) -> int | None:
    """Open one file without following or blocking; None when it is gone."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        return os.open(name, flags, dir_fd=spool_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            why = "not a regular file"
            raise _InvalidSubmissionError(why) from exc
        _log.warning(
            "ticket submission unreadable name=%s error=%s", name, type(exc).__name__
        )
        return None


def _claim(fd: int, spool_fd: int, name: str) -> bool:
    """Lock the open file; False when it is held, finished or renamed elsewhere."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log.debug("ticket submission held elsewhere name=%s", name)
        return False
    try:
        named = os.stat(name, dir_fd=spool_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return os.path.samestat(os.fstat(fd), named)


def _read_submission(fd: int) -> tuple[PendingSubmission, int]:
    """Parse the claimed file and return its byte count; never parse past the cap."""
    with os.fdopen(os.dup(fd), "rb") as handle:
        raw = handle.read(MAX_SUBMISSION_BYTES + 1)
    if len(raw) > MAX_SUBMISSION_BYTES:
        why = "too large"
        raise _InvalidSubmissionError(why)
    try:
        return PendingSubmission.model_validate_json(raw), len(raw)
    except (ValueError, RecursionError) as exc:
        # The class only: a validation message would quote session text.
        raise _InvalidSubmissionError(type(exc).__name__) from None


def _claim_one(
    stack: contextlib.ExitStack[bool | None],
    spool_fd: int,
    name: str,
    *,
    client: str,
    ticket_id: str,
) -> tuple[ClaimedSubmission, int] | None:
    """Claim *name* when it is this ticket's; the lock lives as long as *stack*."""
    with contextlib.ExitStack() as own:
        fd = _open_submission(spool_fd, name)
        if fd is None:
            return None
        own.callback(os.close, fd)
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            why = "not a regular file"
            raise _InvalidSubmissionError(why)
        if mode & _SHARED_BITS:
            why = "group or other access"
            raise _InvalidSubmissionError(why)
        if not _claim(fd, spool_fd, name):
            return None
        submission, size = _read_submission(fd)
        if (submission.client, submission.ticket_id) != (client, ticket_id):
            _log.info(
                "ticket submission for another ticket left name=%s ticket_id=%s"
                " client=%s",
                name,
                ticket_id,
                client,
            )
            return None
        if submission.document is None:
            why = "no document"
            raise _InvalidSubmissionError(why)
        stack.push(own.pop_all())
        claimed = ClaimedSubmission(name, submission, submission.document, spool_fd)
        return claimed, size


@contextlib.contextmanager
def claimed_pending(
    worktree: Path, *, client: str, ticket_id: str
) -> Iterator[list[ClaimedSubmission]]:
    """Claim the ticket's submissions for the body of the ``with``, oldest first.

    Non-GitHub only: the files are opened and parsed. An invalid one is set aside
    and recorded as degraded; another ticket's is left, and counts against
    neither the file nor the byte bound. What is over a bound waits.
    """
    claimed: list[ClaimedSubmission] = []
    total = 0
    with _spool(worktree) as spool_fd, contextlib.ExitStack() as stack:
        names = [] if spool_fd is None else _ordered_names(spool_fd)
        for name in names[:MAX_OPENED]:
            if spool_fd is None or len(claimed) >= MAX_ATTEMPTED:
                break
            if total >= MAX_ATTEMPTED_BYTES:
                break
            try:
                found = _claim_one(
                    stack, spool_fd, name, client=client, ticket_id=ticket_id
                )
            except _InvalidSubmissionError as exc:
                _set_aside(worktree, spool_fd, name, str(exc))
                _degrade(client, ticket_id, "invalid")
                continue
            if found is not None:
                claimed.append(found[0])
                total += found[1]
        yield claimed


# --- recording ---


def record_submission(claimed: ClaimedSubmission) -> None:
    """Record one claimed document under the staleness rule, then remove its file.

    Raises what the record step raises; the file is then still there.
    """
    submission = claimed.submission
    snapshot = snapshot_from_document(
        claimed.document,
        submission.ticket_id,
        submission.client,
        fetched_at=min(submission.submitted_at, datetime.now(UTC)),
    )
    record = record_snapshot(
        snapshot,
        detect_author_conflicts=True,
        only_if_newer=True,
        compare_previous=True,
    )
    if record.superseded:
        carry_conflicts(snapshot)
    _log.info(
        "ticket submission %s ticket_id=%s client=%s session_id=%.64s",
        "superseded" if record.superseded else "recorded",
        submission.ticket_id,
        submission.client,
        submission.session_id,
    )
    claimed.finish()


def keep_failed(claimed: ClaimedSubmission, exc: BaseException) -> None:
    """Keep a submission whose record raised *exc*, and record why."""
    submission = claimed.submission
    _log.warning(
        "ticket submission not recorded; kept ticket_id=%s client=%s error=%s",
        submission.ticket_id,
        submission.client,
        type(exc).__name__,
    )
    claimed.keep_for_retry()
    _degrade(submission.client, submission.ticket_id, _REASON_RECORD_FAILED)


def _ingest_documents(worktree: Path, client: str, ticket_id: str) -> None:
    with claimed_pending(worktree, client=client, ticket_id=ticket_id) as claimed:
        for submission in claimed:
            try:
                record_submission(submission)
            except LockTimeoutError as exc:
                # The next one would wait as long; the rest stay for a later run.
                keep_failed(submission, exc)
                return
            except _RECORD_ERRORS as exc:
                keep_failed(submission, exc)


def _refetch(worktree: Path, client: ClientConfig, ticket_id: str) -> None:
    """GitHub: fetch the ticket, record it, and drop the names listed before."""
    names = list_pending(worktree)
    if not names:
        return
    try:
        snapshot = snapshot_from_github(ticket_id, client.name, client.workspace_path)
        record_snapshot(snapshot, only_if_newer=True)
    except _RECORD_ERRORS as exc:
        _log.warning(
            "ticket submission not refetched; kept ticket_id=%s client=%s error=%s",
            ticket_id,
            client.name,
            type(exc).__name__,
        )
        _degrade(client.name, ticket_id, _REASON_RECORD_FAILED)
        return
    remove_pending(worktree, names)
    _log.info(
        "ticket submission refetched ticket_id=%s client=%s", ticket_id, client.name
    )


def ingest_pending(
    worktree: Path, *, client: ClientConfig, ticket_id: str, allow_fetch: bool
) -> None:
    """Record the submissions left for *ticket_id* in *worktree*. Never raises.

    On a GitHub client nothing is read, and the ticket is fetched again only with
    *allow_fetch*: the callers on the dispatch tick, or holding a lock, pass
    False and leave the files for the Stop hook or the next command run.
    """
    try:
        normalized = normalize_ticket_id(ticket_id)
        if not is_github(client):
            _ingest_documents(worktree, client.name, normalized)
        elif allow_fetch:
            _refetch(worktree, client, normalized)
    except _RECORD_ERRORS as exc:
        _log.warning(
            "ticket submissions not ingested ticket_id=%s client=%s error=%s",
            ticket_id,
            client.name,
            type(exc).__name__,
        )


def ingest_for_session(session: Session, ticket_id: str, *, allow_fetch: bool) -> None:
    """:func:`ingest_pending` for the worktree cw recorded on *session*."""
    worktree = session.worktree_path
    if worktree is None:
        return
    try:
        if not list_pending(worktree):
            return
        client = get_client(session.client)
    except _RECORD_ERRORS as exc:
        _log.warning(
            "ticket submissions not ingested ticket_id=%s client=%s error=%s",
            ticket_id,
            session.client,
            type(exc).__name__,
        )
        return
    ingest_pending(
        worktree, client=client, ticket_id=ticket_id, allow_fetch=allow_fetch
    )


def ingest_for_events(events: Sequence[OrchestratorEvent]) -> None:
    """Ingest for the sessions *events* completed, before their rows advance.

    Local I/O only: this runs on the dispatch tick, so nothing is ever fetched.
    """
    wanted = {
        str(event.payload.get("session_id")): event.payload.get("ticket_id")
        for event in events
    }
    try:
        sessions = [s for s in load_state().sessions if s.id in wanted]
    except _RECORD_ERRORS as exc:
        _log.warning(
            "ticket submissions not ingested: state unreadable error=%s",
            type(exc).__name__,
        )
        return
    for session in sessions:
        ticket_id = wanted[session.id]
        if isinstance(ticket_id, str) and ticket_id:
            ingest_for_session(session, ticket_id, allow_fetch=False)
