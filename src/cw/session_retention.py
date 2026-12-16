"""Retention/archival for the hot ``sessions.json`` state file (#1983).

``load_state()`` is the hottest read path in cw: every command, every
dispatch tick, and every reconcile pass parses and validates the whole file.
Its cost is linear in the number of persisted sessions, and terminal
(COMPLETED/TIMED_OUT) sessions accumulate forever — so the file grows without
bound even though almost none of that history is ever read again.

This module archives terminal sessions older than ``_SESSION_RETENTION_DAYS``
out of ``sessions.json`` into dated cold files (``sessions.<YYYY-MM-DD>.json``,
plain JSONL), mirroring ``cw.events.prune_events``'s archive-then-truncate
shape. Reachable from the CLI as ``cw session prune`` (the manual path) and,
since #2965, from the dispatch loop through :mod:`cw.session_auto_prune`, which
calls :func:`prune_sessions` with a config-driven age and per-run cap.

:func:`archive_file_count_since` counts archive files that could hold sessions
from a given instant onward; it counts, never reads (#3551).

Paths are resolved exclusively through the ``cw.config`` accessors
(``state_dir``/``load_state``/``save_state``/``sessions_lock``), never by
importing ``STATE_DIR``/``STATE_FILE`` directly — see the accessor convention
documented in ``cw.config``.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import BaseModel

from cw._config_migrate import coerce_session_purpose
from cw.config import load_state, save_state, sessions_lock, state_dir, state_file
from cw.dev_queue import load_dev_queue
from cw.models import TERMINAL_SESSION_STATUSES, Session
from cw.reconcile import ticket_id_for_session

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import CwState

# Age (days) past which a terminal session is eligible for archival out of the
# hot sessions.json. 30 days comfortably outlasts any live dispatch episode
# while still bounding the file; sessions that are still referenced by a live
# dev-queue row are exempt regardless of age (see prune_sessions). #1983.
_SESSION_RETENTION_DAYS = 30


class SessionPruneResult(BaseModel):
    """Outcome of a :func:`prune_sessions` call.

    ``cutoff`` is the instant the run pruned before. ``capped`` is True when
    ``max_sessions`` left eligible sessions behind for a later run.
    ``bytes_before``/``bytes_after`` are the ``sessions.json`` sizes around the
    run (0 when the file is absent); they are equal when nothing was pruned.
    """

    archived_count: int
    deleted_count: int
    archive_path: str | None
    kept_count: int
    cutoff: datetime
    capped: bool = False
    bytes_before: int = 0
    bytes_after: int = 0


def _archive_path_for_today() -> Path:
    """Return today's session archive path: ``sessions.<YYYY-MM-DD>.json``.

    Same zero-padded ISO-8601 date convention as
    ``cw.events._archive_path_for_today``, which makes the filenames sort
    lexicographically == chronologically (relied on by
    :func:`find_session_by_id`).
    """
    date_str = datetime.now(UTC).strftime("%Y-%m-%d")
    return state_dir() / f"sessions.{date_str}.json"


def _archive_files_newest_first() -> list[Path]:
    """Return existing session archive files, newest date first.

    ``sessions.json`` itself never matches the glob (it has no date segment).
    """
    return sorted(state_dir().glob("sessions.*.json"), reverse=True)


def archive_file_count() -> int:
    """Return how many dated session archive files exist.

    Exposed for ``cw session list --status completed|timed_out``, which warns
    that archived sessions are deliberately not merged into its output.
    """
    return len(_archive_files_newest_first())


def _archive_file_date(path: Path) -> date | None:
    """The UTC date in ``sessions.<YYYY-MM-DD>.json``, or ``None`` if unparseable."""
    stem = path.name.removeprefix("sessions.").removesuffix(".json")
    try:
        return date.fromisoformat(stem)
    except ValueError:
        return None


def archive_file_count_since(since: datetime) -> int:
    """Count dated archive files that could hold a session anchored at or after *since*.

    Count only: the files are never opened. A session is archived at or after
    its age anchor, and filenames carry the UTC prune date
    (:func:`_archive_path_for_today`), so a file dated before the UTC date of
    *since* cannot hold an in-window session. The bound is loose (the date is
    the prune date, not the session date) but never errs toward hiding one.
    *since* is normalised here: aware values via ``astimezone(UTC)``, naive
    values read as UTC. Filenames that do not parse as a date are skipped.
    """
    since_utc = (
        since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)
    )
    floor = since_utc.date()
    return sum(
        1
        for path in _archive_files_newest_first()
        if (archived := _archive_file_date(path)) is not None and archived >= floor
    )


def _is_prunable(session: Session, *, cutoff: datetime) -> bool:
    """True when *session* is terminal and its age anchor precedes *cutoff*.

    The age anchor is ``completed_at or started_at`` — the same idiom
    ``spawn._collect_prior_attempts_summary`` sorts by. A TIMED_OUT session
    reaped without a completed_at stamp therefore still ages off its
    started_at rather than being pinned in the hot file forever.
    """
    if session.status not in TERMINAL_SESSION_STATUSES:
        return False
    return _age_anchor(session) < cutoff


def _age_anchor(session: Session) -> datetime:
    """The instant a session's age is measured from: ``completed_at or started_at``."""
    return session.completed_at or session.started_at


def _state_file_size() -> int:
    """Size in bytes of ``sessions.json``, or 0 when it does not exist."""
    try:
        return state_file().stat().st_size
    except FileNotFoundError:
        return 0


def _append_to_archive(sessions: list[Session]) -> Path:
    """Append *sessions* as JSONL to today's archive file and return its path."""
    path = _archive_path_for_today()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Why: this append is not atomic with the sessions.json rewrite in
    # prune_sessions, which calls this before save_state(). A crash between
    # the two leaves the archived sessions still present in sessions.json
    # too, so a retried prune re-appends them (duplication, not loss).
    # Accepted for the same reason as the events archive (cw.events.
    # prune_events): the archive is a best-effort cold copy, not a source of
    # truth. The whole payload is built first and written with ONE write():
    # find_session_by_id parses every archive line with no tolerance for a
    # torn one, and the automatic prune (#2965) makes a mid-append failure a
    # recurring possibility rather than an operator-attended one.
    payload = "".join(session.model_dump_json() + "\n" for session in sessions)
    with path.open("a") as f:
        f.write(payload)
    return path


def _partition_sessions(
    sessions: list[Session],
    *,
    cutoff: datetime,
    live_keys: set[tuple[str, str]],
    bound_ids: set[str],
    limit: int | None,
) -> tuple[list[Session], list[Session], bool]:
    """Split *sessions* into ``(candidates, kept, capped)``.

    A session is eligible when it is terminal, older than *cutoff*, has no
    dev-queue row for its ``(client, ticket_id)`` (any status), and is not the
    ``session_id`` of any row. With *limit*, only the oldest *limit* eligible
    sessions become candidates and ``capped`` reports that more were eligible.
    Both returned lists keep ``sessions``' original relative order.
    """
    eligible: list[int] = []
    for index, session in enumerate(sessions):
        ticket = ticket_id_for_session(session.name)
        exempt = (session.client, ticket) in live_keys or session.id in bound_ids
        if _is_prunable(session, cutoff=cutoff) and not exempt:
            eligible.append(index)

    capped = limit is not None and len(eligible) > limit
    if limit is not None:
        oldest_first = sorted(eligible, key=lambda i: _age_anchor(sessions[i]))
        chosen = set(oldest_first[:limit])
    else:
        chosen = set(eligible)

    candidates = [s for i, s in enumerate(sessions) if i in chosen]
    kept = [s for i, s in enumerate(sessions) if i not in chosen]
    return candidates, kept, capped


def prune_sessions(
    *,
    before: datetime | None = None,
    archive: bool = True,
    max_sessions: int | None = None,
) -> SessionPruneResult:
    """Archive terminal sessions older than *before* out of ``sessions.json``.

    Only COMPLETED/TIMED_OUT sessions are eligible; live sessions are kept
    regardless of age. A terminal session is **also** kept regardless of age
    when its ``(client, ticket_id)`` still has any row in the dev queue --
    plain presence, not filtered by that row's status -- or when it is the
    ``session_id`` of any row (#2965: covers session names that do not parse to
    a ticket id). That exemption is what keeps
    ``spawn._collect_prior_attempts_summary`` complete without teaching it to
    read archives (see the comment above that function), and it also keeps a
    session whose completion result has not been consumed by its row.

    Args:
        before: Prune terminal sessions whose ``completed_at or started_at``
            precedes this. Defaults to ``now - _SESSION_RETENTION_DAYS``.
        archive: When True (default), append pruned sessions to
            ``sessions.<YYYY-MM-DD>.json`` before dropping them. When False,
            discard them outright.
        max_sessions: Cap on how many sessions one call prunes (oldest first);
            ``None`` (default) is unbounded. Must be positive. The automatic
            prune (#2965) passes its per-run cap here so a large backlog
            drains over several runs instead of one long lock hold.

    Returns:
        A :class:`SessionPruneResult` describing what happened.

    Raises:
        ValueError: *max_sessions* is not positive.
    """
    if max_sessions is not None and max_sessions <= 0:
        msg = f"max_sessions must be positive, got {max_sessions}"
        raise ValueError(msg)
    # Why not mutate_state: needs to return which sessions were pruned
    # (archive write + result counts) and must consult the dev-queue
    # mid-mutation; mutate_state's callback-only Callable[[CwState], None]
    # signature can do neither.
    # bounded=True (#2491): nothing has happened before the lock, so a
    # timeout is a clean retry.
    with sessions_lock(bounded=True):
        bytes_before = _state_file_size()
        state = load_state()
        queue = load_dev_queue()
        live_keys = {(t.client, t.ticket_id) for t in queue.tasks}
        bound_ids = {t.session_id for t in queue.tasks if t.session_id}
        cutoff = before or (datetime.now(UTC) - timedelta(days=_SESSION_RETENTION_DAYS))

        candidates, kept, capped = _partition_sessions(
            state.sessions,
            cutoff=cutoff,
            live_keys=live_keys,
            bound_ids=bound_ids,
            limit=max_sessions,
        )

        archive_path: str | None = None
        bytes_after = bytes_before
        if candidates:
            if archive:
                archive_path = str(_append_to_archive(candidates))
            state.sessions = kept
            save_state(state)
            bytes_after = _state_file_size()

    return SessionPruneResult(
        archived_count=len(candidates) if archive else 0,
        deleted_count=0 if archive else len(candidates),
        archive_path=archive_path,
        kept_count=len(kept),
        cutoff=cutoff,
        capped=capped,
        bytes_before=bytes_before,
        bytes_after=bytes_after,
    )


def _find_by_prefix(sessions: list[Session], prefix: str) -> Session | None:
    """Resolve *prefix* against *sessions*, id-matches before claude_session_id.

    Two full passes, not one interleaved pass: the old ``_resolve_session``
    (pre-#1983) checked every session's ``id`` first, and only fell back to
    ``claude_session_id`` if no ``id`` matched anywhere in the list — field
    priority decided a cross-field collision, not list position. A single
    interleaved pass would let list position decide instead, silently
    changing which session a colliding prefix resolves to (#1983 review F1).
    """
    for session in sessions:
        if session.id.startswith(prefix):
            return session
    for session in sessions:
        if session.claude_session_id and session.claude_session_id.startswith(prefix):
            return session
    return None


def find_session_by_id(prefix: str, *, state: CwState | None = None) -> Session | None:
    """Resolve *prefix* against sessions.json, then archives newest-first.

    Single-key, stop-on-first-hit point lookup — matches by cw ``id`` or
    ``claude_session_id``, hot-then-archived. Originally built as the one
    archive-reading consumer for ``cw.cli.session_inspect._resolve_session``;
    now also consumed by ``cw.spawn`` and
    ``cw.reconcile.review_recipes.fix_agent`` to resolve a spawn's ``parent=``
    argument, which ``CwState.find_by_name_or_id`` cannot do — that helper
    only checks ``(name, id)`` against the hot state (#2149). Not a generic
    ``iter_all_sessions()`` primitive: deliberately not offered, because a
    full-scan helper would reintroduce the unbounded read this module exists
    to remove. Bounded: each archive file is read at most once per call, and
    the scan stops at the first match per collection (id-priority within
    that collection — see :func:`_find_by_prefix`).

    *state*: an already-loaded ``CwState`` to search instead of calling
    ``load_state()`` again. Lets a caller holding a snapshot from inside
    ``sessions_lock()`` (e.g. ``cw.spawn.spawn_create_impl``) reuse it rather
    than re-reading ``sessions.json`` a second time within the same lock.
    Defaults to ``None``, which preserves the original always-reload behavior.
    """
    if state is None:
        state = load_state()
    hot_match = _find_by_prefix(state.sessions, prefix)
    if hot_match is not None:
        return hot_match

    for archive_path in _archive_files_newest_first():
        archived: list[Session] = []
        for line in archive_path.read_text().splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            # A non-object record is left to model_validate, whose
            # ValidationError (a ValueError) is what callers catch.
            if isinstance(raw, dict):
                coerce_session_purpose(raw)
            archived.append(Session.model_validate(raw))
        archive_match = _find_by_prefix(archived, prefix)
        if archive_match is not None:
            return archive_match
    return None
