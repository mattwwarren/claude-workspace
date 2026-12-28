"""Per-session operator mailbox: append-only JSONL with a consumed cursor.

The transport half of ``cw session send`` (GitHub #2212). Deliberately a
scoped reimplementation of :mod:`cw.events`'s three primitives -- ``flock``
lock file, ``"a"``-mode JSONL append, cursor file -- rather than a
parameterization of that module.

Why not reuse ``cw.events``: that inbox is the *fleet-wide* orchestrator bus,
one shared file and one shared lock for every session, whose producers
correlate through ``ticket_id`` (RFC 0008 / #978). Routing a per-session
mailbox through it would serialize unrelated sessions' appends behind one
lock and force every reader to filter a fleet-wide stream by session id --
the opposite of a mailbox that is greppable per session in a post-mortem.
Per PYTHON-PATTERNS.md's DRY guidance the extraction threshold is three
occurrences; this is the second, and the two differ in partitioning key.

Delivery contract, identical to ``events.read_events``: at-least-once. A
cursor that is not found in the inbox replays from the start, so consumers
must be idempotent.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cw._lock_guard import LockRank, lock_guard
from cw.atomic import atomic_write_text
from cw.config import state_dir
from cw.exceptions import CwError, UnknownInboxMessageError
from cw.models import SessionInboxMessage

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

logger = logging.getLogger(__name__)

# A session id becomes a directory name, so it is validated at this boundary
# rather than trusted: the CLI takes it from an operator-supplied argument,
# and ".." or a separator would resolve the mailbox outside STATE_DIR.
# Matches the character set cw's own ids use (uuid4 hex, or a dashed name).
_SAFE_SESSION_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]*\Z")

_MESSAGE_ID_LENGTH = 8  # mirrors Session.id's uuid4().hex[:8] convention


def _validated(session_id: str) -> str:
    """Return *session_id* if it is safe as a path component, else raise."""
    if not _SAFE_SESSION_ID.match(session_id):
        msg = (
            f"Invalid session id for an inbox path: {session_id!r}."
            " Expected letters, digits, underscore or dash."
        )
        raise CwError(msg)
    return session_id


def session_inbox_dir(session_id: str) -> Path:
    """Return the directory holding one session's mailbox."""
    return state_dir() / "inboxes" / _validated(session_id)


def inbox_path(session_id: str) -> Path:
    """Return the path to a session's append-only inbox JSONL file."""
    return session_inbox_dir(session_id) / "inbox.jsonl"


def _cursor_path(session_id: str) -> Path:
    """Return the path to a session's consumed-cursor file."""
    return session_inbox_dir(session_id) / "cursor.json"


def _lock_path(session_id: str) -> Path:
    """Return the path to a session's inbox lock file."""
    return session_inbox_dir(session_id) / ".inbox.lock"


@contextlib.contextmanager
def _inbox_lock(session_id: str) -> Iterator[None]:
    """Acquire an exclusive file lock for one session's inbox.

    Rank LEAF, keyed per session; lock discipline: ADR-0019.
    """
    lock_path = _lock_path(session_id)
    with lock_guard("session_inbox", lock_path, LockRank.LEAF):
        session_inbox_dir(session_id).mkdir(parents=True, exist_ok=True)
        fd = lock_path.open("w")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            fd.close()


def append_message(session_id: str, *, author: str, body: str) -> SessionInboxMessage:
    """Append one operator message to *session_id*'s inbox and return it."""
    message = SessionInboxMessage(
        id=uuid.uuid4().hex[:_MESSAGE_ID_LENGTH],
        created_at=datetime.now(UTC),
        author=author,
        body=body,
    )
    with _inbox_lock(session_id):
        path = inbox_path(session_id)
        with path.open("a") as f:
            f.write(message.model_dump_json() + "\n")
    return message


def _parse_lines(lines: list[str]) -> list[SessionInboxMessage]:
    """Parse JSONL lines into messages, tolerating only a torn trailing write.

    A torn write truncates mid-record, so the trailing line fails to
    *parse* as JSON at all -- that specific, syntactic failure is tolerated
    on the last line only. Interior JSON corruption re-raises so real
    corruption stays loud -- the same contract as ``events._parse_lines``.

    A trailing line that parses as JSON but fails *schema* validation is a
    different failure: the write was not torn, the record is simply invalid
    (or from an incompatible future version). Tolerating that too would
    silently discard a complete, corrupt operator answer, so
    ``ValidationError`` always re-raises regardless of position (#2212
    review finding 5). Unlike ``events._parse_lines`` there is no
    unknown-enum tolerance to add either: this model carries no enum field,
    so a forward-compatibility skip would have nothing to skip on.
    """
    last_nonempty_idx = max(
        (i for i, line in enumerate(lines) if line.strip()), default=-1
    )
    messages: list[SessionInboxMessage] = []
    for i, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            raw = json.loads(stripped)
        except json.JSONDecodeError as exc:
            if i == last_nonempty_idx:
                logger.warning(
                    "skipping malformed trailing line in session inbox: %s", exc
                )
                continue
            raise
        messages.append(SessionInboxMessage.model_validate(raw))
    return messages


def _read_raw(session_id: str) -> str:
    """Return the inbox file's text ("" when absent). The caller holds the lock.

    Split it on ``"\\n"`` only, never with ``splitlines``: a message body can hold
    U+2028, U+2029 or U+0085, which JSON leaves unescaped and ``splitlines``
    breaks on. :func:`_parse_lines` skips the empty last element.
    """
    path = inbox_path(session_id)
    return path.read_text() if path.exists() else ""


def read_messages(session_id: str) -> list[SessionInboxMessage]:
    """Return every message in *session_id*'s inbox, oldest first."""
    with _inbox_lock(session_id):
        raw_text = _read_raw(session_id)
    if not raw_text:
        return []
    return _parse_lines(raw_text.split("\n"))


def load_cursor(session_id: str) -> str | None:
    """Return the last-consumed message id for *session_id*, or None."""
    path = _cursor_path(session_id)
    if not path.exists():
        return None
    data: dict[str, str] = json.loads(path.read_text())
    return data.get("cursor")


def advance_cursor(session_id: str, message_id: str) -> None:
    """Persist *session_id*'s cursor to *message_id*.

    Writes the cursor file only; the inbox itself is append-only and is never
    rewritten by consumption. That asymmetry is what makes replay idempotent
    -- re-applying a consumed message changes this file, not the record.

    The bare write: it takes no lock, accepts any id and can move the cursor
    backwards. Consumers call :func:`acknowledge` instead.
    """
    path = _cursor_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps({"cursor": message_id, "updated_at": datetime.now(UTC).isoformat()}),
    )


def acknowledge(session_id: str, message_id: str) -> str:
    """Mark *session_id*'s messages consumed through *message_id*.

    Cumulative, and never moves the cursor backwards: a session has more than
    one consumer (its own MCP server and the resume trigger), so a late
    acknowledgement of an older message must not replay a newer one. Returns
    the resulting cursor, which is newer than *message_id* in that case.

    Raises :class:`~cw.exceptions.UnknownInboxMessageError`, with the cursor
    unchanged, when the inbox does not hold *message_id*.
    """
    with _inbox_lock(session_id):
        ids = [m.id for m in _parse_lines(_read_raw(session_id).split("\n"))]
        if message_id not in ids:
            msg = f"No message {message_id!r} in session {session_id}'s inbox."
            raise UnknownInboxMessageError(msg)
        cursor = load_cursor(session_id)
        if cursor in ids and ids.index(cursor) >= ids.index(message_id):
            return cursor
        advance_cursor(session_id, message_id)
    return message_id


def read_unconsumed(session_id: str) -> list[SessionInboxMessage]:
    """Return *session_id*'s messages after its persisted cursor.

    At-least-once: a cursor that no longer appears in the inbox replays every
    message from the start, mirroring ``events.read_events``. Consumers are
    expected to be idempotent.
    """
    # Why one lock for both reads: a cursor read after the lock drops can name a
    # message appended and acknowledged since, which replays consumed messages.
    with _inbox_lock(session_id):
        messages = _parse_lines(_read_raw(session_id).split("\n"))
        cursor = load_cursor(session_id)
    if not messages:
        return []
    if cursor is None:
        return messages
    for i, message in enumerate(messages):
        if message.id == cursor:
            return messages[i + 1 :]
    logger.warning(
        "cursor %s not found in session %s inbox; replaying from start",
        cursor,
        session_id,
    )
    return messages


def _servers_dir(session_id: str) -> Path:
    """Return the directory of a session's inbox-server presence markers."""
    return session_inbox_dir(session_id) / "servers"


@contextlib.contextmanager
def hold_server_presence(session_id: str) -> Iterator[None]:
    """Show, while the block runs, that an inbox server serves *session_id*.

    A liveness signal, not a state lock: it protects no data, takes neither
    ``_inbox_lock`` nor ``lock_guard``, and never waits, because it locks a
    file only it creates (ADR-0019, unguarded by design). The kernel drops the
    lock when the process dies, so a killed server cannot read as present.

    The marker is locked before it gets its ``*.lock`` name and unlinked before
    it is unlocked, so an unlocked ``*.lock`` file is always dead and
    :func:`server_present` may delete it. A ``.tmp`` left by a kill before the
    rename is never matched.
    """
    servers = _servers_dir(session_id)
    servers.mkdir(parents=True, exist_ok=True)
    name = uuid.uuid4().hex
    unpublished = servers / f".{name}.tmp"
    marker = servers / f"{name}.lock"
    with unpublished.open("w") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            unpublished.rename(marker)
            yield
        finally:
            unpublished.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)


def _marker_is_live(marker: Path) -> bool:
    """Whether a server holds *marker*; deletes the marker when none does."""
    try:
        # Read-only, so the probe can never create a marker.
        fd = marker.open("rb")
    except FileNotFoundError:
        return False
    with fd:
        try:
            # Shared, so two concurrent probes do not take each other for a server.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        with contextlib.suppress(OSError):
            marker.unlink(missing_ok=True)
    return False


def server_present(session_id: str) -> bool:
    """Whether a live inbox server is serving *session_id* right now.

    Probes each :func:`hold_server_presence` marker without waiting, and
    removes the ones killed servers left behind. A liveness signal only: it
    says nothing about whether the session reads its messages.
    """
    try:
        entries = list(_servers_dir(session_id).iterdir())
    except FileNotFoundError:
        return False
    # Probe every marker before answering, so one call clears all the dead ones.
    live = [_marker_is_live(entry) for entry in entries if entry.suffix == ".lock"]
    return any(live)
